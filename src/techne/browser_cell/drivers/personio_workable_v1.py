"""Personio and Workable, common with employers in Germany. The consent to data processing is never ticked for a person."""

from techne.browser_cell.drivers import Driver
from techne.browser_cell.submit_lock import Write

DRIVER = Driver(
    "driver_personio_workable_v1", "personio",
    ((r"first_?name", "$pii.first_name"), (r"last_?name", "$pii.last_name"), (r"email", "$pii.email"),
     (r"(?:application\.)?phone", "$pii.phone_e164"), (r"application\.linkedin(?:_profile|_url)?", "$pii.linkedin_url"), (r"location|city", "$pii.city"), (r"address", "$pii.postal_address"),
     (r"(?:documents?[.\[])?(?:cv|resume)\]?", "cv"), (r"(?:documents?[.\[])?cover[-_ ]?letter\]?", "cover"),
     (r"message", "$cover_letter")),
    final=(Write("POST", r"(?:[\w-]+\.)*personio\.(?:de|com)", r"/(?:job/\d+|recruiting/applicant|api/.*appl)"),
           Write("POST", r"apply\.workable\.com", r"/api/v\d/.*(?:apply|application|candidates)")),
)
