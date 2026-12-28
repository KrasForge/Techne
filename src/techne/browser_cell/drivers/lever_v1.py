"""Lever: ``jobs.lever.co/<employer>/<posting>/apply``, one page. Reading a CV there needs an upload; the lock stops
it, because the file goes along with the form anyway."""

from techne.browser_cell.drivers import Driver
from techne.browser_cell.submit_lock import Write

DRIVER = Driver(
    "driver_lever_v1", "lever",
    ((r"name", "$pii.full_name"), (r"email", "$pii.email"), (r"phone", "$pii.phone_e164"), (r"location", "$pii.city"),
     (r"urls\[LinkedIn\]", "$pii.linkedin_url"), (r"urls\[GitHub\]", "$pii.github_url"),
     (r"urls\[(?:Portfolio|Other)\]", "$pii.website_url"), (r"resume|resume-upload-input", "cv"),
     (r"comments", "$cover_letter")),
    # The check for robots by the network in front of Lever. It runs when the page loads and has nothing of the form.
    staging=(Write("POST", r"jobs(?:\.eu)?\.lever\.co", r"/cdn-cgi/challenge-platform/"),),
    final=(Write("POST", r"jobs(?:\.eu)?\.lever\.co", r"/[\w.-]+/[0-9a-f-]+/apply"),),
)
