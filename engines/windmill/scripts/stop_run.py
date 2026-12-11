"""Ends the run as failed with a message, like an n8n "Stop and Error" step. It decides nothing."""


def main(message: str):
    raise RuntimeError(message)
