//! The end of an autopilot task: its final approval, the draft pull request, and moving the ticket
//! once the person has marked every pull request for it as ready. Only with
//! `jira.autopilot.draftPullRequests` on; `autopilot` decides when.
//!
//! The approval is saved with its commit before anything leaves this machine, so an app that closes
//! half-way carries on with the same commit. A failure is never retried: the task goes to the person.
use super::snapshot::{BaseFailure, Blocker, BlockerClass, BlockerKind, texts, workspace};
use super::states::TaskStatus;
use super::store::TaskState;
use super::{Engine, WorkflowError, rules, spec};
use crate::db::table;
use crate::db::{AutopilotTaskRow, AutopilotTicketRow, DbTime, TaskRow};
use crate::github::{DraftPullRequest, GitHubError, PullRequest, pick_pull_request};
use serde_json::{Value, json};

/// GitHub refuses a body over 65,536 characters.
const MAX_BODY_CHARS: usize = 60_000;
const MAX_PLAN_CHARS: usize = 30_000;
const MAX_TEXT_CHARS: usize = 4_000;
const MAX_TITLE_CHARS: usize = 200;

/// What the final checks say, for the approval and for the pull request.
struct FinalCheck {
    /// What would have stopped the task if it did not run unattended, the worst first.
    problems: Vec<Blocker>,
    notes: Vec<Blocker>,
    base_failures: Vec<BaseFailure>,
}

fn not_opened(error: GitHubError) -> WorkflowError {
    WorkflowError::new(format!("Could not open the draft pull request: {error}"), 502)
}

/// The digest of the ticket's title and description as copied from Jira. New comments don't count.
fn ticket_digest(task: &TaskRow) -> Option<String> {
    let copy = std::fs::read_to_string(workspace(task).context_dir.join("jira-issue.md")).ok()?;
    let text = copy.split("\n## Comments").next()?.trim().to_string();
    Some(rules::documents_digest(&[("ticket".to_string(), text)].into_iter().collect()))
}

impl Engine {
    /// Whether autopilot gives final approvals. Without PR sync nothing would notice that a draft was
    /// marked ready, so the ticket would never move.
    pub(super) fn autopilot_opens_drafts(&self) -> bool {
        let config = self.config();
        config.jira.autopilot.enabled && config.jira.autopilot.draft_pull_requests && config.github.pr_sync
    }

    /// Whether nobody is there to ask: problems then go in the draft instead of stopping the task.
    pub(super) fn unattended_mode(&self) -> bool {
        self.autopilot_opens_drafts() && self.config().jira.autopilot.unattended
    }

    /// Whether this task runs unattended: autopilot's own, and not taken over.
    pub(super) fn runs_unattended(&self, task_id: i64) -> Result<bool, WorkflowError> {
        Ok(self.unattended_mode() && self.autopilot_task(task_id)?.is_some_and(|marker| marker.released_at.is_none()))
    }

    /// Whether this approved task still needs its draft pull request.
    pub(super) fn needs_draft_pr(&self, state: &TaskState, marker: &AutopilotTaskRow) -> bool {
        self.autopilot_opens_drafts()
            && marker.released_at.is_none()
            && state.status() == Some(TaskStatus::ReadyForPr)
            && marker.approved_sha.is_some()
            && marker.approved_sha == state.task.current_sha
            && !state.task.pr_sync_paused
    }

    /// Called whoever approves the plan, so a later edit to the ticket can be pointed out.
    pub(super) fn remember_ticket(&self, task: &TaskRow) -> Result<(), WorkflowError> {
        self.update_autopilot_task(task.id, |marker| marker.ticket_digest = ticket_digest(task))
    }

    pub(super) fn update_autopilot_task(
        &self,
        task_id: i64,
        change: impl FnOnce(&mut AutopilotTaskRow),
    ) -> Result<(), WorkflowError> {
        self.db.session(|tx| {
            let Some(row) = table::select_one::<AutopilotTaskRow>(tx, "WHERE task_id = ?1", [task_id])? else {
                return Ok(());
            };
            let mut changed = row.clone();
            change(&mut changed);
            table::update(tx, &row, &changed)?;
            Ok(())
        })
    }

    /// Everything that stands between the task and its pull request, refused if any of it stops the task.
    fn autopilot_final_check(&self, state: &TaskState, drift: &[Blocker]) -> Result<FinalCheck, WorkflowError> {
        let (blockers, base_failures) = self.final_check(state.key())?;
        let unattended = self.unattended_mode();
        let (passed, stops): (Vec<_>, Vec<_>) =
            drift.iter().cloned().chain(blockers).partition(|blocker| blocker.passes(unattended));
        if !stops.is_empty() {
            return Err(WorkflowError::conflict(texts(stops).join("; ")));
        }
        let (mut problems, mut notes): (Vec<_>, Vec<_>) =
            passed.into_iter().partition(|blocker| blocker.class == BlockerClass::Listed);
        problems.sort_by_key(|blocker| blocker.kind);
        let approved_text = self.autopilot_task(state.task.id)?.and_then(|marker| marker.ticket_digest);
        if approved_text.is_some() && approved_text != ticket_digest(&state.task) {
            let edited = "The Jira ticket was edited after its plan was approved";
            notes.push(Blocker::noted(BlockerKind::Other, edited));
        }
        // Whether it does what was asked comes before everything else.
        notes.sort_by_key(|blocker| blocker.kind != BlockerKind::RequirementsUnverified);
        Ok(FinalCheck { problems, notes, base_failures })
    }

    /// The checks behind autopilot's final approval, and the record of it. The caller holds the task's
    /// lock and saves `state`.
    pub(super) fn autopilot_final_approval(
        &self,
        state: &mut TaskState,
        drift: &[Blocker],
    ) -> Result<(), WorkflowError> {
        let check = self.autopilot_final_check(state, drift)?;
        let sha = state.task.current_sha.clone();
        self.update_autopilot_task(state.task.id, |marker| marker.approved_sha = sha.clone())?;
        let mut data = json!({"sha": sha, "listedInPullRequest": texts(check.notes)});
        let (message, level) = if self.unattended_mode() {
            let passed_over = texts(check.problems);
            data["passedOver"] = json!(passed_over);
            if passed_over.is_empty() {
                ("Final approval by autopilot in unattended mode. No problems were passed over".into(), "info")
            } else {
                let passed_over = passed_over.join("; ");
                (format!("Final approval by autopilot in unattended mode. Passed over: {passed_over}"), "warning")
            }
        } else {
            ("Final approval by autopilot: nothing serious stands in the way".into(), "info")
        };
        state.log(message, None, level, Some(data));
        Ok(())
    }

    // ------------------------------------------------------------------------------ the draft

    pub(super) async fn open_autopilot_pr(&self, state: &TaskState) -> Result<(), WorkflowError> {
        let opened = match self.draft_pr(state).await {
            Ok(pr) => self.apply_github_pr(state.key(), &pr).await.map(drop),
            Err(error) => Err(error),
        };
        match opened {
            Ok(()) => Ok(()),
            // The person stepped in meanwhile, or switched autopilot off.
            Err(_) if !self.still_needs_draft_pr(state)? => Ok(()),
            Err(error) => {
                let mut reason = format!("Autopilot handed this task back: {error}");
                let passed_over = self.passed_over(state.key())?;
                if !passed_over.is_empty() {
                    let approved = format!(". It was approved in unattended mode in spite of: {passed_over}");
                    reason = reason.trim_end_matches('.').to_string() + &approved;
                }
                self.release_from_autopilot(state.key(), &reason).await.map(drop)
            }
        }
    }

    /// The problems unattended mode did not stop for. The person has to know them before opening the
    /// pull request by hand.
    fn passed_over(&self, key: &str) -> Result<String, WorkflowError> {
        if !self.unattended_mode() {
            return Ok(String::new());
        }
        let mut listed = self.final_check(key)?.0;
        listed.retain(|blocker| blocker.class == BlockerClass::Listed);
        Ok(texts(listed).join("; "))
    }

    fn still_needs_draft_pr(&self, state: &TaskState) -> Result<bool, WorkflowError> {
        let now = self.db.session(|tx| TaskState::load(tx, state.key()))?;
        Ok(self.autopilot_task(state.task.id)?.is_some_and(|marker| self.needs_draft_pr(&now, &marker)))
    }

    /// Push the approved commit and open its draft, or find the one an earlier try opened.
    async fn draft_pr(&self, state: &TaskState) -> Result<PullRequest, WorkflowError> {
        let task: &TaskRow = &state.task;
        let settings = self.config().github.clone();
        let source = self.github_source.read().unwrap_or_else(|p| p.into_inner()).clone();
        let repo = self.reviewed_branch_repo(task).await?;
        let existing = || async {
            let found = source.pull_requests_for_branch(&settings, &repo, &task.branch_name).await;
            found.map(|prs| pick_pull_request(&prs, &task.created_at))
        };
        if let Some(pr) = existing().await.map_err(not_opened)? {
            return Ok(pr);
        }
        let drift = self.checkpoint_drift(state, task.current_sha.as_deref()).await?;
        let check = self.autopilot_final_check(state, &drift)?;
        let body_file = workspace(task).final_dir.join("pull-request.md");
        let body = self.draft_body(state, &check)?;
        crate::pyfile::write_text(&body_file, &body).map_err(|e| WorkflowError::new(e.to_string(), 500))?;
        self.push_reviewed_branch(task).await?;
        // The push can take minutes, and the person may have stepped in.
        if !self.still_needs_draft_pr(state)? {
            return Err(WorkflowError::conflict("the task changed while its branch was being pushed"));
        }
        let ticket = self.ticket_key(state.key());
        let title = format!("{ticket}: {}", task.jira_title.as_deref().unwrap_or("fix from AgentFlow"));
        let title: String = title.chars().take(MAX_TITLE_CHARS).collect();
        let (base, branch) = (task.base_branch.as_str(), task.branch_name.as_str());
        let draft = DraftPullRequest { repo: &repo, base, branch, title: &title, body_file: &body_file };
        let created = match source.create_draft(&settings, draft).await {
            Ok(url) => source.pull_request(&settings, &url).await,
            Err(error) => Err(error),
        };
        match created {
            Ok(pr) => Ok(pr),
            // gh can fail after GitHub made it (a timeout), and someone may have opened one meanwhile.
            Err(error) => existing().await.ok().flatten().ok_or_else(|| not_opened(error)),
        }
    }

    // ------------------------------------------------------------------------------ its text

    fn draft_body(&self, state: &TaskState, check: &FinalCheck) -> Result<String, WorkflowError> {
        let task: &TaskRow = &state.task;
        let ticket = self.ticket_key(&task.jira_key);
        let config = self.config();
        let link = match config.jira.base_url.as_deref() {
            Some(site) => format!("[{ticket}]({}/browse/{ticket})", site.trim_end_matches('/')),
            None => ticket.clone(),
        };
        let assessment = newest_result(state, spec::FINAL_ARCHITECT);
        let implementation = newest_result(state, spec::IMPLEMENTER);
        let text = |key: &str| clipped(assessment[key].as_str().unwrap_or_default(), MAX_TEXT_CHARS);
        let documents = workspace(task).requirement_files().map_err(|e| WorkflowError::new(e.to_string(), 500))?;
        let mut assumptions = clipped(documents.get("assumptions").map_or("", String::as_str), MAX_TEXT_CHARS);
        assumptions += &format!("\n\n{}", bullets(&implementation["assumptions"]));

        let mut body = not_ready(&check.problems);
        body += &format!(
            "**Opened by AgentFlow's Jira autopilot for {link}.** It gave the final approval itself, so no person has \
             reviewed this change yet.\n"
        );
        section(&mut body, "Check first", &attention(check, assessment, implementation));
        section(&mut body, "What changed", &format!("{}\n\n{}", text("taskSummary"), text("implementationPerformed")));
        section(&mut body, "Other pull requests for this ticket", &self.related(task, &ticket)?);
        section(&mut body, "Tests", &text("testsPerformed"));
        let risks = [("Overall", "overallRisk"), ("Regression", "regressionRisk"), ("Security", "securityRisk")];
        let risks: Vec<String> = risks
            .iter()
            .filter(|(_, key)| !text(key).is_empty())
            .map(|(label, key)| format!("- {label}: {}", text(key)))
            .collect();
        section(&mut body, "Risk", &risks.join("\n"));
        section(&mut body, "Known issues", &bullets(&implementation["knownIssues"]));
        section(&mut body, "Assumptions", &assumptions);
        if let Some(plan) = documents.get("implementationPlan").filter(|plan| !plan.trim().is_empty()) {
            let plan = clipped(plan, MAX_PLAN_CHARS);
            body += &format!("\n<details>\n<summary>The plan it was built from</summary>\n\n{plan}\n\n</details>\n");
        }
        Ok(clipped(&without_mentions(&without_local_paths(&body, task)), MAX_BODY_CHARS))
    }

    /// The ticket's work in other repositories. GitHub itself links an earlier pull request back to
    /// this one, because this text names it.
    fn related(&self, task: &TaskRow, ticket: &str) -> Result<String, WorkflowError> {
        let (row, tasks) = self.ticket_tasks(ticket)?;
        let mut lines: Vec<String> = tasks
            .iter()
            .filter(|(other, _)| other.id != task.id && other.status != TaskStatus::Cancelled.as_str())
            .map(|(other, _)| match &other.pr_url {
                Some(url) => format!("- {url}"),
                None => format!("- `{}`: not open yet", other.branch_name),
            })
            .collect();
        for target in row.iter().flat_map(|row| row.linked.0.as_array().into_iter().flatten()) {
            let name = target["project"].as_str().unwrap_or("another repository");
            lines.push(format!("- {name}: not started yet"));
        }
        if lines.is_empty() {
            return Ok(String::new());
        }
        lines.push(if task.jira_key == ticket {
            "\nMerge those first: this change may rely on them.".into()
        } else {
            "\nMerge this one first: the ticket's main change may rely on it.".into()
        });
        Ok(lines.join("\n"))
    }

    // ------------------------------------------------------------------------------ marked ready

    /// The ticket's row and all of its tasks, the main one first.
    #[allow(clippy::type_complexity)]
    fn ticket_tasks(
        &self,
        ticket: &str,
    ) -> Result<(Option<AutopilotTicketRow>, Vec<(TaskRow, AutopilotTaskRow)>), WorkflowError> {
        self.db.session(|tx| {
            let row = table::select_one(tx, "WHERE ticket_key = ?1", [ticket])?;
            let markers: Vec<AutopilotTaskRow> = table::select(tx, "WHERE ticket_key = ?1 ORDER BY task_id", [ticket])?;
            let mut tasks = Vec::new();
            for marker in markers {
                if let Some(task) = table::select_one::<TaskRow>(tx, "WHERE id = ?1", [marker.task_id])? {
                    tasks.push((task, marker));
                }
            }
            Ok((row, tasks))
        })
    }

    /// `key`'s pull request was just marked ready: move the ticket if that was the last one.
    pub(super) async fn move_ticket_when_ready(&self, key: &str, ticket: &str) -> Result<(), WorkflowError> {
        let (row, tasks) = self.ticket_tasks(ticket)?;
        let merged = |task: &TaskRow| task.status == TaskStatus::Merged.as_str();
        let live: Vec<_> = tasks.iter().filter(|(task, _)| task.status != TaskStatus::Cancelled.as_str()).collect();
        // Linked tasks are only created while autopilot still looks after the main one.
        let main_active = live.iter().any(|(task, marker)| task.jira_key == ticket && marker.released_at.is_none());
        let to_come = main_active && row.is_some_and(|row| row.linked.0.as_array().is_some_and(|l| !l.is_empty()));
        if to_come || !live.iter().all(|(task, marker)| marker.pr_ready_at.is_some() || merged(task)) {
            let message = format!("{ticket} stays where it is until its other pull requests are ready too");
            return self.log_on_task(key, message, "info").await;
        }
        // All merged already: the ticket is past code review.
        if !live.iter().all(|(task, _)| merged(task)) {
            self.transition_jira_for_pr(key).await;
        }
        Ok(())
    }

    /// The person recorded a pull request for an autopilot task by hand. PR sync looks at it next and
    /// says whether it is ready; where it can't look, recording it counts as that.
    pub(super) async fn recorded_by_hand(
        &self,
        key: &str,
        marker: &AutopilotTaskRow,
        url: &str,
    ) -> Result<(), WorkflowError> {
        let github = self.config().github.clone();
        if github.pr_sync && crate::github::is_pr_url(url, &github.hosts) {
            return Ok(());
        }
        self.update_autopilot_task(marker.task_id, |marker| marker.pr_ready_at = Some(DbTime::now()))?;
        self.move_ticket_when_ready(key, &marker.ticket_key).await
    }
}

pub(super) fn newest_result<'a>(state: &'a TaskState, node_key: &str) -> &'a Value {
    let node = state.node(node_key).map(|node| node.id).ok();
    let run = state.runs.iter().filter(|run| Some(run.node_id) == node).max_by_key(|run| run.id);
    run.map_or(&Value::Null, |run| &run.result.0)
}

/// The warning a pull request with problems opens with, the worst first.
fn not_ready(problems: &[Blocker]) -> String {
    if problems.is_empty() {
        return String::new();
    }
    let short = |text: &String| clipped(&text.split_whitespace().collect::<Vec<_>>().join(" "), 300);
    let lines = problems.iter().map(|problem| {
        let details: Vec<String> = problem.details.iter().map(short).collect();
        let heading = match problem.kind {
            BlockerKind::OpenFindings => {
                let findings = details.iter().map(|finding| format!("- Open review finding {finding}\n"));
                return findings.collect::<String>();
            }
            BlockerKind::TestsFailed => "Tests fail, and nobody showed that all of them failed before this change",
            BlockerKind::VerificationFailed => "AgentFlow's own verification failed",
            _ => &problem.text,
        };
        match details.as_slice() {
            [] => format!("- {heading}\n"),
            [only] => format!("- {heading}: {only}\n"),
            several => format!("- {heading}:\n  - {}\n", several.join("\n  - ")),
        }
    });
    format!(
        "**Not ready to merge.** Autopilot ran unattended and did not stop for these problems. Check them before \
         anything else:\n\n{}\n",
        lines.collect::<String>()
    )
}

/// What the person should look at before anything else, the most important first.
fn attention(check: &FinalCheck, assessment: &Value, implementation: &Value) -> String {
    let mut lines = Vec::new();
    for blocker in &check.notes {
        lines.push(match blocker.kind {
            BlockerKind::TestsFailed => {
                let failures = check.base_failures.iter().map(|failure| {
                    let evidence = failure.evidence.split_whitespace().collect::<Vec<_>>().join(" ");
                    format!("\n  - {}: {}", failure.test, clipped(&evidence, 300))
                });
                format!(
                    "- These tests fail, and the reviewer saw them fail without this change too:{}",
                    failures.collect::<String>()
                )
            }
            BlockerKind::NoCommands => {
                "- AgentFlow did not run any tests itself: no verification commands are configured".into()
            }
            BlockerKind::Uncertainty => {
                let doubts = bullets(&assessment["outstandingUncertainty"]);
                format!("- The final check left these points open:\n  {}", doubts.replace('\n', "\n  "))
            }
            BlockerKind::TestsUnverified => {
                let notes = implementation["tests"]["notes"].as_str().unwrap_or("no test results were reported");
                format!("- The test results are not confirmed: {}", clipped(notes, 300))
            }
            BlockerKind::RequirementsUnverified => {
                "- The final check did not confirm that this does everything the ticket asks for".into()
            }
            _ => format!("- {}", blocker.text),
        });
    }
    lines.join("\n")
}

fn section(body: &mut String, title: &str, text: &str) {
    if !text.trim().is_empty() {
        *body += &format!("\n## {title}\n\n{}\n", text.trim());
    }
}

fn bullets(items: &Value) -> String {
    let items = items.as_array().into_iter().flatten().filter_map(Value::as_str).filter(|item| !item.trim().is_empty());
    items.map(|item| format!("- {}", clipped(item, 600))).collect::<Vec<_>>().join("\n")
}

/// At most `limit` characters, with a code block the cut left open closed again.
fn clipped(text: &str, limit: usize) -> String {
    let text = text.trim();
    if text.chars().count() <= limit {
        return text.into();
    }
    let mut cut: String = text.chars().take(limit).collect();
    let fences = cut.lines().filter(|line| line.trim_start().starts_with("```")).count();
    cut += if fences % 2 == 1 { "\n```\n\n[...]" } else { " [...]" };
    cut
}

/// Folders on this computer mean nothing on GitHub, and their paths can name the person.
fn without_local_paths(text: &str, task: &TaskRow) -> String {
    let home = ["USERPROFILE", "HOME"].into_iter().filter_map(|name| std::env::var(name).ok());
    let homes = home.filter(|path| path.len() > 3).map(|path| (path, "~/"));
    let mut text = text.to_string();
    for (path, instead) in [(task.worktree_path.clone(), ""), (task.task_dir.clone(), "")].into_iter().chain(homes) {
        for form in [path.replace('/', "\\"), path.replace('\\', "/")] {
            for separator in ["\\", "/"] {
                text = text.replace(&format!("{form}{separator}"), instead);
            }
        }
    }
    text
}

/// The text comes from agents and a ticket, and is posted as the person: it must not notify anyone.
fn without_mentions(text: &str) -> String {
    let mut out = String::with_capacity(text.len());
    let mut chars = text.chars().peekable();
    while let Some(c) = chars.next() {
        out.push(c);
        if c == '@' && chars.peek().is_some_and(|next| next.is_alphanumeric()) {
            out.push('\u{200b}');
        }
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn text_from_a_ticket_notifies_nobody() {
        assert_eq!(
            without_mentions("ask @acme/team, a@b.c or @ noon"),
            "ask @\u{200b}acme/team, a@\u{200b}b.c or @ noon"
        );
    }

    #[test]
    fn a_cut_does_not_leave_a_code_block_open() {
        let cut = clipped(&format!("```\n{}\n```", "x".repeat(50)), 20);
        assert_eq!(cut.matches("```").count(), 2);
        assert_eq!(clipped(" short ", 20), "short");
    }
}
