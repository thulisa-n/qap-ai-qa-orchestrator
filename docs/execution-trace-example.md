# Execution Trace Example

This page shows a representative execution trace returned by QAP after
`POST /jira/full-qa-flow-async` completes.

## How to retrieve it

1. Trigger async flow and capture `jobId` from response.
2. Query:
   - `GET /jobs/{jobId}`
   - `GET /jobs/{jobId}/trace`

## Sample trace payload

Illustrative shape from `GET /jobs/{jobId}/trace` after a successful one-pass job. Token counts below are not a measured run.

```json
{
  "jobId": "9f6f4f9d-1f4a-438f-bf9f-f4b8892ef001",
  "issueKey": "QAP-22",
  "status": "succeeded",
  "executionTrace": {
    "steps": [
      "generate_tests",
      "analyze_coverage",
      "generate_playwright",
      "critic_validation",
      "automation_decision",
      "validator_gate",
      "remediation_planning",
      "governance_gate",
      "jira_reporting"
    ],
    "taskCreated": true,
    "retryAttempted": false,
    "retryCount": 0,
    "maxHealAttempts": 3,
    "stopReason": null,
    "attemptState": {
      "attempts": [
        {
          "attemptNumber": 1,
          "strategy": "initial_generation",
          "outcome": "passed"
        }
      ],
      "finalOutcome": "passed"
    },
    "llmUsage": {
      "callCount": 4,
      "promptTokens": 0,
      "completionTokens": 0,
      "totalTokens": 0,
      "estimatedCostUsd": 0.0,
      "maxModelTurns": 12,
      "maxEstimatedCostUsd": 1.0,
      "stopReason": null
    }
  },
  "criticDecision": {
    "overallScore": 0.9,
    "verdict": "pass",
    "isAcceptable": true
  },
  "validatorDecision": {
    "isValid": true,
    "verdict": "pass",
    "findings": [],
    "suggestedFixes": []
  },
  "remediationDecision": {
    "action": "none",
    "status": "not_needed",
    "notes": []
  },
  "governanceDecision": {
    "framework": "ISTQB Foundation 4.0 (baseline principles mapping)",
    "allowedForAutomation": true,
    "requiresHumanApproval": false,
    "coverageRatio": 0.86,
    "automationRisk": "medium",
    "criticOverallScore": 0.9,
    "criticAcceptable": true,
    "violations": [],
    "summary": "Governance gate passed."
  },
  "decisionExplanation": {
    "summary": "Automation path allowed because critic, validator, and governance gates passed.",
    "reasons": ["Critic overall score: 0.9."],
    "blocked": false
  },
  "error": null
}
```

## How to interpret

- `executionTrace.steps`: ordered chain of decisions and gates.
- `criticDecision.verdict`: `pass` or `needs_revision`.
- `validatorDecision.verdict`: `pass`, `needs_fix`, or `fail`.
- `remediationDecision.action`: `none`, `heal`, or `escalate`.
- `governanceDecision.allowedForAutomation`: whether the policy gate allowed the automation task. The summary is `Governance gate passed.` or `Governance gate blocked automation task creation.`
- `executionTrace.llmUsage`: token totals and the estimated USD cost for the job. `maxModelTurns` is 12 and `maxEstimatedCostUsd` is 1 unless the env caps are changed.
- `executionTrace.stopReason`: set when a cap stops a later heal retry. A cap on the first pass does not store this trace; the job status is `failed` and the reason is `error`.
- `taskCreated`: whether an automation task was created.
