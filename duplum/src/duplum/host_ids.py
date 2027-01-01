"""Typed owner-client namespace answers; these values contain no request body."""
from dataclasses import dataclass
from enum import Enum


class HostIdReservation(str, Enum):
    RESERVED = 'reserved'
    TAKEN = 'taken'
    UNAVAILABLE = 'unavailable'


class HostIdState(str, Enum):
    FREE = 'free'
    DELIVERY = 'delivery'
    RESERVED = 'reserved'
    UNAVAILABLE = 'unavailable'


@dataclass(frozen=True)
class HostIdStatus:
    state: HostIdState
    category: str = ''


class UnsentAbsence(str, Enum):
    FREE = 'free'
    REFUSED_NOT_SUBMITTED = 'refused_not_submitted'
    OCCUPIED = 'occupied'
