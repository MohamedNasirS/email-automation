# Website submissions: the contract with adiragroups.com

The website's server sends every resume, question and employer request to the
CRM through one route. The sending half is `server/lib/crm-sender.mjs` in the
website's codebase; this is what the two agree on.

```
POST {CRM_API_URL}/website/submissions
X-Website-Key: {WEBSITE_SERVICE_KEY}
Content-Type: multipart/form-data

payload   JSON, below
file      the resume, optional, up to 10 MB
```

The key is the website's own. The WhatsApp bot's key does not open this route,
and this key opens nothing else. With `WEBSITE_SERVICE_KEY` unset on the CRM
every request is refused.

## Payload

Only `application_id` and `kind` are required. Everything else may be null or
missing. Unknown fields are ignored. Text over its limit is trimmed, not
refused: messages and the roles needed to 10,000 characters, the rest to 200.

```jsonc
{
  "application_id": "the website's id for this submission",
  "kind": "candidate",             // candidate | query | employer
  "form": "job",                   // job | jobseeker | consultation | contact | employer
  "submitted_at": "2026-12-26T08:59:00Z",

  "name": null,                    // null when the form did not ask for it
  "email": "", "phone": "", "whatsapp": "",
  "city": "", "state": "",
  "country": "India",              // where the applicant lives, never the destination

  "job": { "id": "", "title": "", "country": "Qatar" },   // country = where the job is
  "details": {
    "experience_years": "", "current_employer": "", "linkedin": "",
    "education":  [{ "degree": "", "institution": "", "year": "" }],
    "experience": [{ "title": "", "company": "", "years": "" }]
  },

  "query": {
    "type": "general",             // general | employer_partnerships | job_seeker | visa
    "message": "", "looking_for": "",
    "answered": true               // only on one staff already resolved on the website
  },

  "employer": {
    "company": "", "hiring_country": "", "roles_needed": "",
    "hiring_timeframe": "", "message": ""
  },

  "resume_name": "ravi-cv.pdf",
  "file_missing": false            // true: there was a resume, but the file is gone
}
```

A query's `submitted_at` is the date the CRM shows and sorts by, so questions
asked before the two were connected arrive with their real age. One marked
`answered` is given an owner and filed closed, without an alert.

## Answer

HTTP 200 with

```json
{ "status": "created", "kind": "candidate", "reference": "CAN-…", "code": null, "message": "" }
```

| Answer | Meaning | The website |
|---|---|---|
| `created` | New candidate, query (`QRY-…`) or enquiry (`ENQ-…`) | is done |
| `updated` | Added to a candidate already on file | is done |
| `refused` | Declined for good; `code` says why (`foreign_nationality`) | is done, shows the reason |
| `processing` | An earlier attempt is still running | tries again later |
| `error` | Temporary; `code` says why (`ocr_unavailable`) | tries again later |
| 401 | Wrong key, or none set here | tries again later, and says so loudly |
| 422 | The request itself is wrong | stops, marks it failed |
| 5xx | Something broke here | tries again later |

## Sending twice is safe

`application_id` is the key. A repeat gets the first answer back and creates
nothing, including after a crash between saving the record and answering. An
attempt that has not answered for 15 minutes is taken for dead, and the next
repeat finishes its work.

When OCR is down the answer is `error` until six hours after the submission
first arrived. After that the candidate is created from what they typed, marked
**Needs review**, with the file kept.
