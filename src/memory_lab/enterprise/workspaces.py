"""Relational workspace identities, sessions and membership transitions."""

import secrets
import time
from contextlib import contextmanager
from uuid import uuid4

from fastapi import HTTPException

from memory_lab.core.models import utc_now_iso

SCHEMA = [
    """CREATE TABLE IF NOT EXISTS users (id TEXT PRIMARY KEY, issuer TEXT NOT NULL,
       subject TEXT NOT NULL, email TEXT NOT NULL, UNIQUE (issuer, subject))""",
    """CREATE TABLE IF NOT EXISTS organizations (id TEXT PRIMARY KEY, name TEXT NOT NULL,
       owner_id TEXT REFERENCES users(id))""",
    """CREATE TABLE IF NOT EXISTS teams (id TEXT PRIMARY KEY REFERENCES tenants(id),
       org_id TEXT NOT NULL REFERENCES organizations(id), max_source_bytes BIGINT CHECK(max_source_bytes>=0), job_limit INTEGER NOT NULL DEFAULT 2 CHECK(job_limit > 0))""",
    """CREATE TABLE IF NOT EXISTS memberships (team_id TEXT REFERENCES teams(id), user_id TEXT REFERENCES users(id),
       role TEXT NOT NULL CHECK(role IN ('viewer','editor','admin')), PRIMARY KEY(team_id,user_id))""",
    """CREATE TABLE IF NOT EXISTS user_sessions (digest TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id),
       expires BIGINT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS invitations (id TEXT PRIMARY KEY, team_id TEXT NOT NULL REFERENCES teams(id),
       email TEXT NOT NULL, role TEXT NOT NULL, digest TEXT UNIQUE NOT NULL, expires BIGINT NOT NULL,
       accepted_by TEXT REFERENCES users(id), revoked INTEGER NOT NULL DEFAULT 0)""",
    "CREATE INDEX IF NOT EXISTS job_scheduler ON jobs(status,tenant_id,created_at)",
]


class Workspaces:
    def __init__(self, store):
        self.store = store

    @contextmanager
    def transaction(self):
        with self.store.write_transaction() as conn:
            yield conn

    def login(self, issuer, subject, email):
        from memory_lab.enterprise.store import hash_secret

        token = secrets.token_urlsafe(32)
        with self.transaction() as c:
            user = self.store._fetchone(
                c,
                """INSERT INTO users(id,issuer,subject,email) VALUES(?,?,?,?)
                ON CONFLICT(issuer,subject) DO UPDATE SET email=excluded.email RETURNING id""",
                (uuid4().hex, issuer, subject, email.casefold()),
            )
            self.store._execute(
                c, "DELETE FROM user_sessions WHERE expires<=?", (int(time.time()),)
            )
            self.store._execute(
                c,
                "INSERT INTO user_sessions VALUES(?,?,?)",
                (hash_secret(token), user["id"], int(time.time()) + 28800),
            )
        return token

    def user(self, token):
        from memory_lab.enterprise.store import hash_secret

        with self.store._conn() as c:
            row = self.store._fetchone(
                c,
                """SELECT u.* FROM user_sessions s JOIN users u ON u.id=s.user_id
                WHERE digest=? AND expires>?""",
                (hash_secret(token), int(time.time())),
            )
        if not row:
            raise HTTPException(401, "Session expired")
        return row

    def logout(self, token):
        from memory_lab.enterprise.store import hash_secret

        with self.transaction() as c:
            self.store._execute(
                c, "DELETE FROM user_sessions WHERE digest=?", (hash_secret(token),)
            )

    def teams(self, user):
        with self.store._conn() as c:
            return self.store._fetchall(
                c,
                """SELECT t.id,t.name,m.role,o.id AS org_id,o.name AS organization, (o.owner_id=m.user_id) AS owner
                FROM memberships m JOIN tenants t ON t.id=m.team_id JOIN teams g ON g.id=t.id
                JOIN organizations o ON o.id=g.org_id WHERE m.user_id=? ORDER BY o.name,t.name,t.id""",
                (user,),
            )

    def provision(self, user, name, request_id, org_id=None):
        from memory_lab.enterprise.store import hash_secret

        identity = hash_secret(f"{user}:{org_id}:{request_id}")
        team = "team-" + identity[:32]
        with self.transaction() as c:
            if org_id:
                if not self.store._fetchone(
                    c,
                    "SELECT id FROM organizations WHERE id=? AND owner_id=?",
                    (org_id, user),
                ):
                    raise HTTPException(403, "Organization owner required")
            else:
                org_id = "org-" + identity[:32]
                self.store._execute(
                    c,
                    "INSERT INTO organizations VALUES(?,?,?) ON CONFLICT(id) DO NOTHING",
                    (org_id, name, user),
                )
            existing = self.store._fetchone(
                c, "SELECT org_id FROM teams WHERE id=?", (team,)
            )
            if not existing:
                self.store._execute(
                    c,
                    "INSERT INTO tenants(id,name,created_at) VALUES(?,?,?)",
                    (team, name, utc_now_iso()),
                )
                self.store._execute(
                    c, "INSERT INTO teams(id,org_id) VALUES(?,?)", (team, org_id)
                )
                self.store._execute(
                    c, "INSERT INTO memberships VALUES(?,?,'admin')", (team, user)
                )
        return {"org_id": org_id, "team_id": team}

    def members(self, team):
        with self.store._conn() as c:
            return self.store._fetchall(
                c,
                """SELECT u.id,u.email,m.role FROM memberships m JOIN users u ON u.id=m.user_id
                WHERE m.team_id=? ORDER BY u.email""",
                (team,),
            )

    def change_member(self, team, user, role):
        with self.transaction() as c:
            current = self.store._fetchone(
                c,
                "SELECT role FROM memberships WHERE team_id=? AND user_id=?",
                (team, user),
            )
            if not current:
                raise HTTPException(404, "Member not found")
            if current["role"] == "admin" and role != "admin":
                admins = self.store._fetchone(
                    c,
                    "SELECT count(*) AS n FROM memberships WHERE team_id=? AND role='admin'",
                    (team,),
                )
                if admins["n"] <= 1:
                    raise HTTPException(409, "Team requires an administrator")
            if role:
                self.store._execute(
                    c,
                    "UPDATE memberships SET role=? WHERE team_id=? AND user_id=?",
                    (role, team, user),
                )
            else:
                self.store._execute(
                    c,
                    "DELETE FROM memberships WHERE team_id=? AND user_id=?",
                    (team, user),
                )

    def invite(self, team, email, role, settings):
        from memory_lab.enterprise.mail import send_invitation
        from memory_lab.enterprise.store import hash_secret

        token = secrets.token_urlsafe(32)
        email = email.strip().casefold()
        invite_id = uuid4().hex
        # Keep the last working invitation valid until SMTP accepts its replacement.
        with self.transaction() as c:
            self.store._execute(
                c,
                """INSERT INTO invitations
                (id,team_id,email,role,digest,expires,revoked) VALUES(?,?,?,?,?,?,2)""",
                (
                    invite_id,
                    team,
                    email,
                    role,
                    hash_secret(token),
                    int(time.time()) + 604800,
                ),
            )
        send_invitation(settings, email, team, token)
        with self.transaction() as c:
            self.store._execute(
                c,
                """UPDATE invitations SET revoked=1
                WHERE team_id=? AND email=? AND revoked=0 AND accepted_by IS NULL""",
                (team, email),
            )
            self.store._execute(
                c,
                "UPDATE invitations SET revoked=0 WHERE id=? AND revoked=2",
                (invite_id,),
            )
        return {"id": invite_id}

    def accept(self, token, user):
        from memory_lab.enterprise.store import hash_secret

        with self.transaction() as c:
            row = self.store._fetchone(
                c, "SELECT * FROM invitations WHERE digest=?", (hash_secret(token),)
            )
            if not row or row["revoked"] or row["expires"] <= time.time():
                raise HTTPException(410, "Invitation expired or revoked")
            if not user["email"] or row["email"] != user["email"]:
                raise HTTPException(403, "Verified invitation email required")
            if row["accepted_by"] and row["accepted_by"] != user["id"]:
                raise HTTPException(409, "Invitation already accepted")
            if not row["accepted_by"]:
                self.store._execute(
                    c,
                    "INSERT INTO memberships VALUES(?,?,?) ON CONFLICT(team_id,user_id) DO NOTHING",
                    (row["team_id"], user["id"], row["role"]),
                )
                self.store._execute(
                    c,
                    "UPDATE invitations SET accepted_by=? WHERE id=?",
                    (user["id"], row["id"]),
                )
            membership = self.store._fetchone(
                c,
                "SELECT role FROM memberships WHERE team_id=? AND user_id=?",
                (row["team_id"], user["id"]),
            )
            if not membership:
                raise HTTPException(410, "Membership has been removed")
            return {"team_id": row["team_id"], "role": membership["role"]}
