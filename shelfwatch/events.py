"""Event names used in traces, in one place so the code, tests and SAFETY.md agree."""

RUN_STARTED = "run.started"
RUN_STAGE = "run.stage"
RUN_STOP_REQUESTED = "run.stop_requested"
RUN_FINISHED = "run.finished"

TOOL_CALL = "tool.call"
TOOL_RESULT = "tool.result"
TOOL_FAILED = "tool.failed"
TOOL_CANCELLED = "tool.cancelled"
FETCH_REDIRECT = "fetch.redirect"
FETCH_ADDRESS_RETRY = "fetch.address_retry"
FETCH_RETRY = "fetch.retry"

POLICY_DENIED = "policy.denied"
BUDGET_DENIED = "budget.denied"
BUDGET_REPORT = "budget.report_due"

LLM_CALL = "llm.call"
LLM_RESULT = "llm.result"
LLM_FAILED = "llm.failed"
LLM_DECISION = "llm.decision"

CANDIDATE_STATE = "candidate.state"
FLAG_RAISED = "flag.raised"
FILE_WRITTEN = "file.written"
FILE_EXISTS = "file.exists"
NETWORK_RECORDED = "network.recorded"
