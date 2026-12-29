"""Passing a change of a file on to what was made of it: recording -> transcript -> translation.

The caller holds ``store.lock(identity)``. Locks are only ever taken down the chain (flock is not
reentrant, and a file is never derived from itself), so this cannot deadlock with the jobs writing
a transcript or a translation, which hold the lock of their source.
"""

from memory_lab.core.models import AccessPolicy
from memory_lab.drive.transcribe import share_transcripts, transcripts_of
from memory_lab.drive.translate import move_translation, share_translation
from memory_lab.storage.filesystem.store import FileStore


def share_derived(store: FileStore, identity: str, policy: AccessPolicy | None) -> None:
    share_translation(store, identity, policy)
    share_transcripts(store, identity, policy)
    for transcript in transcripts_of(store, identity):
        with store.lock(transcript):
            share_translation(store, transcript, policy)


def move_derived(store: FileStore, identity: str, folder_id: str | None) -> None:
    move_translation(store, identity, folder_id)
    for transcript in transcripts_of(store, identity):
        with store.lock(transcript):
            for doc in store.versions(transcript):
                if doc.folder_id != folder_id:
                    store.save_document(doc.model_copy(update={"folder_id": folder_id}), keep_order=True)
            move_translation(store, transcript, folder_id)
