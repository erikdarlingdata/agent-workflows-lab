"""Ends the run as failed with a message, like an n8n "Stop and Error" step. The message comes as one JSON text
(workflow_flow.data) that this step parses. It decides nothing."""
import json


def main(message: str):
    raise RuntimeError(json.loads(message))
