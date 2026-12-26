# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""The refusals of ``EXTENSIONS.md``: each an HTTP status, a ``code`` a
client matches on, a ``detail`` for a person, and the fields its section
names (``fields``). Nothing was written by a refused write or close; a
504 ``outcome_unknown`` alone does not know, and a 500 ``write_landed``
alone says that it was.

None is a ``ValueError``: the transports answer those 422 (a refused
event), and these are not refusals of an event."""
from __future__ import annotations

import random
from typing import Any

_DRAW = random.SystemRandom()
"""``Busy``'s draws: the system's, which keeps no state, so that neither a
seed set in the process nor a fork of it makes two draw the same."""


class Refused(Exception):
    """A refusal with its status, code and fields."""

    status = 500
    code = "refused"

    def __init__(self, detail: str, **fields: Any) -> None:
        super().__init__(detail)
        self.fields = fields

    def body(self) -> dict[str, Any]:
        """The answer's body: ``{"detail", "code", ...fields}``."""
        return {"detail": str(self), "code": self.code, **self.fields}

    def headers(self, retry_after_max_s: int) -> dict[str, str]:
        """What a REST answer carries beside it."""
        return {}


class WriteFields(Refused):
    """§1: the stamped fields of a write, not as §1 has them."""

    status, code = 422, "write_fields"


class CloseFields(Refused):
    """§7: the close's body, not as §7 has it."""

    status, code = 422, "close_fields"


class UnknownField(Refused):
    """Contract 2's REST bodies (CONTRACT.md §5, "Errors"): a field the
    body does not take, named in ``fields`` and never by its value; in a
    batch, an event's key other than ``kind`` and ``payload``, with the
    event's ``index``. Nothing was written, made, read or closed."""

    status, code = 422, "unknown_field"


class CredentialRefused(Refused):
    """§8: the close, or ``DELETE /instances/{id}``, without the close
    credential, with a wrong one, or with none set."""

    status, code = 403, "credential_refused"


class InstanceClosed(Refused):
    """§7: a write to a closed instance."""

    status, code = 410, "instance_closed"


class WriteKeyReused(Refused):
    """§3: a write key the instance holds for another write (``held``)."""

    status, code = 409, "write_key_reused"


class Moved(Refused):
    """§4: a claim whose write carried events has a number above the
    write's ``read_at`` (``number``, the largest such)."""

    status, code = 409, "moved"


class NumberTaken(Refused):
    """§4: the write's number is not above every claim's (``number``, the
    largest)."""

    status, code = 409, "number_taken"


class CloseMoved(Refused):
    """§7: the instance's committed rows are not ``expect_seq`` (``seq``,
    their count)."""

    status, code = 409, "close_moved"


class ClosedAt(Refused):
    """§7: the instance was closed at another seq (``seq``)."""

    status, code = 409, "closed_at"


class LogNotLifted(Refused):
    """§7: the close, on a log in contract v1's form."""

    status, code = 409, "log_not_lifted"


class NotLanded(Refused):
    """§6: no write under that key has committed (``bound_s``)."""

    status, code = 404, "not_landed"


class Busy(Refused):
    """§10: past its bound before its ``COMMIT`` was sent (rolled back,
    nothing written, not landed), or a read past its bound (nothing read),
    or any request no connection to the database could be made for.
    Never the answer to a write whose ``COMMIT`` is done (§10)."""

    status, code = 503, "busy"

    def headers(self, retry_after_max_s: int) -> dict[str, str]:
        """``Retry-After``, from 1 to ``retry_after_max_s`` whole seconds,
        drawn anew for each answer: writes refused together are not all sent
        again together."""
        return {"Retry-After": str(_DRAW.randint(1, retry_after_max_s))}


class OutcomeUnknown(Refused):
    """§10: a ``COMMIT`` whose fate is not known. A resend by key settles
    it (§3)."""

    status, code = 504, "outcome_unknown"


class WriteLanded(Refused, RuntimeError):
    """§10: the write is in the log, and its answer could not be read:
    ``Busy``, ``RecordOverLimit`` and ``LogLifted`` each say that nothing
    was written, so none of them may be its answer."""

    status, code = 500, "write_landed"


class LabelLimit(Refused):
    """§15: a write after one of whose events a label is past
    ``label_limit``: ``datum`` names the node ("⊥" for the nogoods),
    ``environments`` how many it has, ``limit`` the setting; in a batch,
    ``index`` the event's place. Nothing was written."""

    status, code = 422, "label_limit"


class WorkLimit(Refused):
    """§15: a write that would take more than ``work_limit`` units of work
    (``limit``); ``datum`` names the node it had come to, and in a batch
    ``index`` the event. Nothing was written."""

    status, code = 422, "work_limit"


class RecordLimit(Refused):
    """§15: a write that would take the record's labels and nogoods past
    ``record_limit`` assumptions named (``limit``; ``named``, how many when
    it was stopped), when an event of it is folded or on the way there; in a
    batch, ``index`` the event. Nothing was written."""

    status, code = 422, "record_limit"


class RecordOverLimit(Refused):
    """§15: a read of, or a write to, an instance whose log takes its record
    past ``label_limit`` or ``record_limit`` (``setting`` says which,
    ``limit`` its value) at the row ``seq``: its record is not folded.
    Nothing was written; a higher setting folds it."""

    status, code = 409, "record_over_limit"


class Contract1InForce(Refused):
    """The opening section: under contract 1, a stamped field, the close and
    the lookup; nothing written or read."""

    status, code = 409, "contract_1_in_force"
