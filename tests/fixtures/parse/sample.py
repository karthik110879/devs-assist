import os
from pkg import helper


def outer():
    def inner():
        helper()
    inner()


class User:
    """User record."""

    def save(self):
        helper()
