"""Any other form. Nothing is known in advance, so a model maps the fields and more goes to a person."""

from techne.browser_cell.drivers import Driver
from techne.browser_cell.submit_lock import Write

NO_EXCEPTIONS: tuple[Write, ...] = ()
DRIVER = Driver(
    "generic", None,
    ((r"first[-_ ]?name|given-name", "$pii.first_name"), (r"last[-_ ]?name|family-name", "$pii.last_name"),
     (r"full[-_ ]?name", "$pii.full_name"), (r"e-?mail", "$pii.email"), (r"phone|tel", "$pii.phone_e164"),
     (r"resume|cv", "cv"), (r"cover[-_ ]?letter", "cover")),
    staging=NO_EXCEPTIONS,
)
