"""Recruitee (Tellent): ``<employer>.recruitee.com/o/<posting>/c/new``, or the same path at the employer's own address."""

from techne.browser_cell.drivers import Driver
from techne.browser_cell.submit_lock import Write

DRIVER = Driver(
    "driver_recruitee_v1", "recruitee",
    ((r"candidate\.name", "$pii.full_name"), (r"candidate\.email", "$pii.email"), (r"candidate\.phone", "$pii.phone_e164"),
     (r"candidate\.cv", "cv"), (r"candidate\.coverLetterFile", "cover"), (r"candidate\.coverLetter", "$cover_letter")),
    # The lock allows the hosts of this application only, so any host here means one of those.
    final=(Write("POST", r".+", r"/(?:[\w.-]+/)*candidates(?:[/?]|$)"),),
)
