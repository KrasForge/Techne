"""softgarden: ``<employer>.career.softgarden.de/application/?jobId=<number>``, a wizard that starts with the CV.

It checks a file as soon as the page has it, and asks for a ticket just before the application itself."""

from techne.browser_cell.drivers import Driver
from techne.browser_cell.submit_lock import Write

HOST, API = r"(?:pcw-api|[\w-]+\.career)\.softgarden\.de", r"/(?:[\w-]+/)*widgets/"
DRIVER = Driver(
    "driver_softgarden_v1", "softgarden",
    ((r"cv-file", "cv"), (r"(?:applicationData\.)?(?:first_?name|vorname)", "$pii.first_name"), (r"(?:applicationData\.)?(?:last_?name|nachname)", "$pii.last_name"),
     (r"(?:applicationData\.)?e-?mail", "$pii.email"), (r"(?:applicationData\.)?(?:phone|telefon)", "$pii.phone_e164"), (r"(?:applicationData\.)?(?:city|ort)", "$pii.city")),
    uploads=(Write("POST", HOST, API + r"(?:file/scan|upload/ticket|application/cv)(?:\?|$)"),),
    final=(Write("POST", HOST, API + r"application/application(?:\?|$)"),),
)
