"""Task workflows installed with the Worker release."""
from . import review_workflow


REGISTERED = {review_workflow.WORKFLOW: review_workflow}
