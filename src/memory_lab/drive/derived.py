"""Passing a change of a file on to what was made of it: recording -> transcript -> translation.

The jobs writing a transcript or a translation hold the lock of their source and then wait for the
space. So whoever holds the space must never wait for a file: a move takes every lock of the chain
together with the space (``made_from``, ``lock_all``) before it starts. Sharing holds no lock of a
space, and takes the locks one by one down the chain.
"""

from collections.abc import Callable

from memory_lab.core.models import AccessPolicy, Document
from memory_lab.drive import access
from memory_lab.drive.transcribe import locked_transcripts, share_transcripts, transcripts_of
from memory_lab.drive.translate import move_translation, output_id, share_translation
from memory_lab.storage.filesystem.store import FileStore


def share_derived(store: FileStore, identity: str, policy: AccessPolicy | None) -> None:
    share_translation(store, identity, policy)
    share_transcripts(store, identity, policy)
    for transcript in transcripts_of(store, identity):
        with store.lock(transcript):
            share_translation(store, transcript, policy)


def made_from(store: FileStore, identity: str) -> list[str]:
    """Every file made of this one, or being made: what a move of it has to lock.

    A version that was never transcribed is left out, as each lock is an open file. A job writing a new
    transcript holds the lock of the recording, so the caller sees it when it checks again under the locks.
    """
    transcripts = locked_transcripts(store, identity)
    return [output_id(identity), *transcripts, *(output_id(transcript) for transcript in transcripts)]


def move_derived(
    store: FileStore,
    identity: str,
    left: str | None,
    folder_id: str | None,
    folder_of: Callable[[Document], str | None],
) -> None:
    """Take what was made of a file along from ``left``. A transcript that was put elsewhere stays there,
    and with it its translation. The caller holds the locks of ``identity`` and of ``made_from`` it.
    """
    move_translation(store, identity, folder_id)
    for transcript in transcripts_of(store, identity):
        versions = store.versions(transcript)
        if not versions or folder_of(access.current_of(versions)) != left:
            continue
        for doc in versions:
            if doc.folder_id != folder_id:
                store.save_document(doc.model_copy(update={"folder_id": folder_id}), keep_order=True)
        move_translation(store, transcript, folder_id)
