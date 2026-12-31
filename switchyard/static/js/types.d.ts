// Types of what the server sends, for `tsc --checkJs` (tsconfig.json). The files that run are the .js files: this one is never loaded
// by the page and is not a module (it only declares). A field is null where the server's code can send null: switchyard/runner.py
// (`run_view`), switchyard/workflow.py (`view`), switchyard/tracker.py (`Task`), switchyard/collector.py (`state`).

/** Defined by md.js, a classic script loaded before the modules: Markdown text to a list of DOM nodes. */
declare const markdown: (text: string) => Node[];

interface Project { id: string; repo: string; default_branch: string; tracker: string; default_kind: string;
                    state_in_progress: string | null; state_in_review: string | null; state_done: string | null }

interface Approval { state: "approved" | "withdrawn"; by: string; mirror?: string; tries?: number; lapsed?: boolean }

interface Task { ref: string; key: string; title: string; url: string; state: string; kind: string | null; brief: string; criteria: string[];
                 plan_approved: boolean; category: string; parent_ref: string | null; marker: string | null; trusted: boolean | null; ready: boolean; approval: Approval | null }

interface Pr { number: number; title: string; url: string; branch: string; draft: boolean; review: string; checks: string; updated_at: string; failing: string[] }

interface Usage { agent: string; window: string; used_pct: number; resets_at: number; source: string; observed_at: number }

interface Figures { input: number; output: number; cache_write: number; cache_read: number; cost_usd: number; stages: number; of: number }

interface RunStage { seq: number; name: string; agent: string; status: string; started_at: number | null; turns: number | null;
                     last_output_at: number | null; tool: string | null; tokens: {input: number; cache_write: number; cache_read: number} | null; stall_after: number; caps: {turns: number; seconds: number} | null }

interface Run { id: string; project: string; task_ref: string | null; key: string | null; title: string | null; author: string; branch: string;
                worktree: string; started_at: number; ended_at: number | null; outcome: string | null; status: string; workflow_id: string | null;
                plan_id: string | null; workflow_state: string | null; stage: RunStage | null; turns: number; seconds: number;
                run_caps: {turns: number; seconds: number} | null; pr_url: string | null; questions: string[] | null; reviewed: boolean;
                position: {phase: string | null; next_stage: string | null}; sent_back_from: string | null; superseded: boolean; merged: boolean;
                send_back?: {why_not: string | null} | null; sent_back_text?: string | null; failing_checks?: string[];
                waits?: {agent: string; window: string | null; until: number; text: string} | null;
                figures: Figures | null; task_figures?: Figures | null }

interface WorkflowChild { plan_id: string; task_ref: string; task_key: string; depends_on: string[]; dropped: boolean }

interface Workflow { id: string; project: string; task_ref: string; kind: string; state: string; design_path: string | null; design_pr: number | null;
                     approved_sha: string | null; revisions: number; created_at: number; ended_at: number | null; runs: number; active_runs: number;
                     key: string; title: string; children: WorkflowChild[] }

/** A session the process list found: a hand-started one, or one of a run. `status` is null when no process is live. */
interface Session { agent: string; session_id: string; id: string | null; kind: string; cwd: string; name: string; state: string | null;
                    status: string | null; waiting_for: string | null; started_at: number; project: string; activity: string | null }

/** A recorded event (`records.query`); `at` is epoch seconds, `time` the same as ISO 8601. */
interface EventRow { id: number; at: number; time: string; level: "info" | "warn" | "error"; kind: string; run_id: string | null; task: string | null;
                     message: string; data: Record<string, any>; seen: boolean }

/** `GET /api/state`, and what the event stream carries. Fields the page does not read are not listed. */
interface Snapshot { server_time: number; projects: Project[]; hand_sessions: Session[]; tasks: Record<string, Task[]>; prs: Record<string, Pr[]>;
                     pr_failures: Record<string, Record<string, string[]>>;
                     usage: Usage[]; errors: Record<string, string>; runs: Run[]; workflows: Workflow[]; merged: Record<string, boolean>;
                     pilot: {runs: number; review_ready: number; crossings: number}; runner: boolean; setup: boolean;
                     events: {count: number; events: EventRow[]};
                     [field: string]: any }
