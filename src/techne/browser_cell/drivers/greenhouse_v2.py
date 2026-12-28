"""Greenhouse: ``boards.greenhouse.io`` and ``job-boards.greenhouse.io``, on their own or in a frame."""

from techne.browser_cell.drivers import Driver
from techne.browser_cell.submit_lock import Write

HOST = r"(?:[a-z-]+\.)*greenhouse\.io"
DRIVER = Driver(
    "driver_greenhouse_v2", "greenhouse",
    ((r"first_name|job_application\[first_name\]", "$pii.first_name"), (r"last_name|job_application\[last_name\]", "$pii.last_name"),
     (r"preferred_name", "$pii.first_name"), (r"email|job_application\[email\]", "$pii.email"),
     (r"phone|job_application\[phone\]", "$pii.phone_e164"), (r"candidate-location|job_application\[location\]", "$pii.city"),
     (r"resume(_text)?|job_application\[resume\]", "cv"), (r"cover_letter|job_application\[cover_letter\]", "cover"),
     (r"cover_letter_text", "$cover_letter")),
    # A file goes to a presigned address of their storage before the form is sent.
    uploads=(Write("POST", r"grnhse-prod-jben-us-(?:east|west)-\d\.s3\.amazonaws\.com", r"/(?:\?.*)?$"),),
    final=(Write("POST", HOST, r"/(?:embed/)?[\w.-]+(?:/jobs/\d+|/job_app)?"),),
)
