# Job filtering rules

What this project decides about a job before anything is sent to the server. The result is one of
**bid**, **manual check** or **skip**.

Whether the job is software work at all is judged first, then client spend and rate, then hire rate.

## Not software work

A job that is plainly not software work is a **skip**. Every rule here is applied before the job's
work history is looked up (those lookups are rate-limited by Vollna), and a skipped job's history is
never looked up. The word lists are in `relevance.py`.

- Anything technical keeps the job: a tech word in the title or skill tags (`WordPress`, `CRM`,
  `AI`, `Automation`, …), or a programming term in the description (`API`, `Python`, `GitHub`, …).
- Only when there is none does the title or skill tags naming other work make it a skip:
  bookkeeping, tax, sales, cold calling, lead generation, recruiting, virtual assistant, legal,
  insurance, video editing, graphic design, Google/Meta Ads, coaching, real estate, …
- Neither: kept, and judged by the client rules below.

Vague jobs are kept on purpose: missing a real job is worse than letting an unrelated one through.
The reason shown is the word that decided it, e.g. `not software work: "Bookkeep" and nothing technical`.

## Client rules

Two values decide it, both from the client block of a Vollna page:

| Field | Where it comes from | Example |
|---|---|---|
| Total spent | `total spent` | `$301701` |
| Average hourly rate paid | `avg hourly rate` | `21.04/hr` |

| Total spent | Average hourly rate | Result |
|---|---|---|
| ≥ $100K | ≥ $20/hr | **bid** |
| ≥ $100K | $10 to under $20/hr | **manual check** |
| ≥ $100K | < $10/hr | **skip** |
| < $100K | ≥ $20/hr | **bid** |
| < $100K | < $20/hr | **manual check** |
| none (new client) | none | **bid** |

A **new client** is one Vollna shows with no spend and no hourly rate at all, because the account
is too new to have any history. Example: the client on filter 47052, registered three days before.

So $20/hr or more is a **bid** whatever the spend, and the client rules skip only a client who
has spent $100K or more and pays under $10/hr. Exactly $20/hr counts as **bid**, and exactly
$10/hr as **manual check**.

## Hire rate

Checked after the table above, on every job it did not already skip:

| Hire rate | Jobs the client has posted | Result |
|---|---|---|
| under 16% | 5 or more | **skip** |
| under 16% | under 5 | unchanged: too few jobs to judge by |
| 16% or more | any | unchanged |
| not shown | any | unchanged |

Both come from the client block (`80% hire rate`, `66 jobs posted`). Exactly 16% is not under 16%,
so it stands. The reason shown says what the result would have been, e.g.
`hires on 3% of jobs (< 16%) over 63 posted; otherwise manual check: …`.

## Open points

Not covered yet, left as **manual check** until decided:

- **Half-missing values**: a client with spend but no hourly rate, which happens when they have
  only ever hired on fixed price. That is not a new client, so the "new client → bid" rule does
  not apply.
- **Fixed-price jobs**, where an hourly rate says nothing about the budget on offer.

## Still to define

- What happens to each result: which of them reach the server, and in what form.
- Whether anything from project info (hours per week, duration, experience level, project type)
  or the client's work history changes the outcome.
