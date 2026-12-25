"""Submissions sent through adiragroups.com, filed in the CRM.

The website's server posts each one to `POST /website/submissions`:

    api          the route and its key
    payload      the shape of a submission
    submissions  one record per submission, however often it is sent
    candidates   job applications, with or without a resume
    resume       reading the resume, and telling a bad file from a busy service
    people       whether the applicant is somebody already on file

Queries go to `app.db.general_queries` and employer requests to
`app.db.b2b_enquiries`. The contract is in `website-submissions-contract.md`.
"""
