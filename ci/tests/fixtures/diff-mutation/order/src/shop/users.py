"""Users of an invented shop."""


def add(users, name):
    users[name] = len(name) + 1
    return users


def rename(users, old, new):
    users[new] = users.pop(old) + 1
    return users
