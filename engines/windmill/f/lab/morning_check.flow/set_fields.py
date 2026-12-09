"""Gives back its input, so that a flow step can hold fields that later steps read, like an n8n Set step. The fields
are made by the input expression of the step in the flow. It decides nothing."""


def main(value=None):
    return value
