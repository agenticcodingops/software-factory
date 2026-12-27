"""Who may delete an account of an invented shop."""


def may_delete(user, age, log):
    log.append(len(log))
    return age > 30
