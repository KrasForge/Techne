"""Ashby: ``jobs.ashbyhq.com``. Everything is a POST there, reading too, so the operation decides.

It saves each field as it is filled in and takes a file at once. Until a person has signed, neither gets out."""

from techne.browser_cell.drivers import Driver
from techne.browser_cell.submit_lock import Write

HOST, API = r"jobs\.ashbyhq\.com", r"/api/non-user-graphql\?op="
HANDLE = Write("POST", HOST, API + r"ApiCreateFileUploadHandle$")
DRIVER = Driver(
    "driver_ashby_v1", "ashby",
    ((r"_systemfield_name", "$pii.full_name"), (r"_systemfield_email", "$pii.email"), (r"_systemfield_phone", "$pii.phone_e164"),
     (r"_systemfield_location", "$pii.city"), (r"_systemfield_resume", "cv"), (r"_systemfield_cover_?letter", "cover")),
    # The search for a place gets the city that is typed, without a name.
    staging=(Write("POST", HOST, API + r"Api(?:JobPosting|JobBoardWithTeams|OrganizationFromHostedJobsPageName|AutocompleteGeoLocation)$"),),
    uploads=(HANDLE, Write("POST", HOST, API + r"Api(?:SetFormValue(?:ToFile)?|AddManyFilesToFormValue)$")),
    final=(Write("POST", HOST, API + r"ApiSubmit(?:SingleApplicationForm|ApplicationForm|MultipleForms)Action$"),),
    handle=HANDLE,
)
