"""Parcels of an invented shop."""


def parcels(items, count=0):
    while items > 0:
        items -= 10
        count += 1
    return count
