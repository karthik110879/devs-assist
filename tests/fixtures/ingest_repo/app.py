import os

from util import Base, helper


def run():
    print("x")
    helper()
    missing()
    os.getcwd()


class User(Base):
    def save(self):
        super().save()
        self.touch()

    def touch(self):
        def stamp():
            return len("x")

        return stamp()
