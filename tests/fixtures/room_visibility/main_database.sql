BEGIN TRANSACTION;
CREATE TABLE account_admin_grants (
                    owner_id TEXT PRIMARY KEY REFERENCES accounts (owner_id)
                );
CREATE TABLE account_session_renewals (
                    token_digest BLOB NOT NULL PRIMARY KEY REFERENCES account_sessions(token_digest),
                    secret_digest BLOB NOT NULL
                ) WITHOUT ROWID
                ;
CREATE TABLE account_sessions (
        token_digest BLOB NOT NULL PRIMARY KEY,
        owner_id TEXT NOT NULL REFERENCES accounts(owner_id),
        expires_at INTEGER NOT NULL,
        purpose TEXT NOT NULL DEFAULT 'enrollment'
            CHECK (purpose IN ('enrollment', 'console'))
    );
INSERT INTO "account_sessions" VALUES(X'3673A39BA9808D308A30CB4D03CBAEB44553C8AEB5AF98B6BE22292E01ECCE82','88019993-b110-4f34-a814-3c8ddfd6d0b1',1798197454,'enrollment');
INSERT INTO "account_sessions" VALUES(X'47A9288398E4C9E9AAC0CDAACC1743D6101C0565DF255B793D01EB2B92288F8A','3931e551-6303-415a-b5cc-bf5fb6f27f8b',1798197454,'enrollment');
INSERT INTO "account_sessions" VALUES(X'3A55AAA23DDB2348CC75C4A6CE3349CB61EE3B7FB46D711903BA9D2F4C1512B2','80a918dc-2641-4b25-847b-6785ad8054c3',1798197454,'enrollment');
CREATE TABLE accounts (
        owner_id TEXT NOT NULL PRIMARY KEY,
        username TEXT NOT NULL UNIQUE,
        password_digest TEXT NOT NULL,
        disabled INTEGER NOT NULL DEFAULT 0 CHECK (disabled IN (0, 1))
    );
INSERT INTO "accounts" VALUES('88019993-b110-4f34-a814-3c8ddfd6d0b1','alice','$argon2id$v=19$m=19456,t=2,p=1$L3jr2FgX3nuQZ6BOlW1+LA$OCM5jmrZDNKWzKn9yckZCNlZ5wtgnvFR3TRi4Wa8C14',0);
INSERT INTO "accounts" VALUES('3931e551-6303-415a-b5cc-bf5fb6f27f8b','bobby','$argon2id$v=19$m=19456,t=2,p=1$Nlix+YnUUoyPiCzmgz3ycw$9Pmx7R2tcoZ5drIc7x6u/oWU2TdeTdPIfie515Ezaxs',0);
INSERT INTO "accounts" VALUES('80a918dc-2641-4b25-847b-6785ad8054c3','carol','$argon2id$v=19$m=19456,t=2,p=1$p7FMGz+AX/VifOBvoz68aw$261r2B4Y1OljEz+1nQv5hQQo/107snT7EJTdZQ5wtno',0);
CREATE TABLE child_rooms (
        room_id TEXT PRIMARY KEY REFERENCES rooms(room_id),
        parent_room_id TEXT NOT NULL REFERENCES rooms(room_id) CHECK (parent_room_id != room_id),
        creator_member_id TEXT NOT NULL REFERENCES members(member_id),
        client_request_id TEXT NOT NULL,
        fingerprint TEXT NOT NULL,
        created_at TEXT NOT NULL,
        expires_us INTEGER NOT NULL,
        offered_epoch INTEGER,
        renewed_from_us INTEGER,
        renewed_by TEXT REFERENCES members(member_id), offered_member_id TEXT REFERENCES members(member_id),
        UNIQUE (creator_member_id, client_request_id)
    );
INSERT INTO "child_rooms" VALUES('29c6e2b1-3649-4cb5-a592-a2a8ae0385ab','605a1dfa-6c35-43d5-94c8-50464795b888','db8dc675-10be-40e4-8925-71ad4f018b69','child-1','f63350739d2cacb2c12e747bbbfd4ed216f6696b370d12e9617fd674736e83ba','2026-12-13T12:00:00Z',1797181200000000,NULL,NULL,NULL,NULL);
CREATE TABLE deployment_identity (
                    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                    deployment_id TEXT NOT NULL
                );
INSERT INTO "deployment_identity" VALUES(1,'b4d0d3be-c3bc-43ff-8870-9c2c7e0ef2bc');
CREATE TABLE displaced_member_tokens (
        token_digest BLOB PRIMARY KEY,
        member_id TEXT NOT NULL REFERENCES members(member_id),
        binding_epoch INTEGER NOT NULL,
        kind TEXT NOT NULL CHECK (kind IN ('released', 'displaced')),
        previous_harness TEXT NOT NULL,
        previous_session_key TEXT NOT NULL,
        displaced_by_harness TEXT,
        displaced_by_session_key TEXT,
        at TEXT NOT NULL,
        cooldown_until_us INTEGER
    );
CREATE TABLE dms (
        dm_id TEXT PRIMARY KEY,
        member_low TEXT NOT NULL REFERENCES members(member_id),
        member_high TEXT NOT NULL REFERENCES members(member_id),
        expired_through_message_id INTEGER,
        UNIQUE (member_low, member_high),
        CHECK (member_low < member_high)
    );
INSERT INTO "dms" VALUES('8bb597e8-4078-4990-8a32-314ba2b31869','6331ec69-30fb-491b-8396-8d85b1cb2c4b','db8dc675-10be-40e4-8925-71ad4f018b69',NULL);
INSERT INTO "dms" VALUES('bf45a4ff-499f-4c3f-beb9-d6d272866471','220c012d-ad81-4a86-871b-713487118445','db8dc675-10be-40e4-8925-71ad4f018b69',NULL);
CREATE TABLE id_counters (
        counter TEXT PRIMARY KEY CHECK (counter IN ('message_id', 'event_id')),
        last_id INTEGER NOT NULL CHECK (last_id >= 0)
    );
INSERT INTO "id_counters" VALUES('message_id',7);
INSERT INTO "id_counters" VALUES('event_id',19);
CREATE TABLE inbox_events (
        event_id INTEGER PRIMARY KEY,
        member_id TEXT NOT NULL REFERENCES members(member_id),
        message_id INTEGER NOT NULL REFERENCES messages(message_id),
        kind TEXT NOT NULL CHECK (kind IN ('message', 'mention', 'dm')),
        acknowledged INTEGER NOT NULL DEFAULT 0 CHECK (acknowledged IN (0, 1)), processed_at TEXT, wake_attempt_epoch INTEGER, wake_attempt_number INTEGER, last_wake_epoch INTEGER, last_wake_attempt INTEGER, former_batch_ambiguous INTEGER NOT NULL DEFAULT 0 CHECK (former_batch_ambiguous IN (0, 1)),
        UNIQUE (member_id, message_id)
    );
INSERT INTO "inbox_events" VALUES(7,'6331ec69-30fb-491b-8396-8d85b1cb2c4b',1,'message',0,NULL,NULL,NULL,NULL,NULL,0);
INSERT INTO "inbox_events" VALUES(8,'805712ef-ea65-4bd2-b2b9-688a83e71ba9',1,'message',0,NULL,NULL,NULL,NULL,NULL,0);
INSERT INTO "inbox_events" VALUES(9,'6331ec69-30fb-491b-8396-8d85b1cb2c4b',2,'message',0,NULL,NULL,NULL,NULL,NULL,0);
INSERT INTO "inbox_events" VALUES(10,'db8dc675-10be-40e4-8925-71ad4f018b69',2,'message',0,NULL,NULL,NULL,NULL,NULL,0);
INSERT INTO "inbox_events" VALUES(12,'6331ec69-30fb-491b-8396-8d85b1cb2c4b',3,'dm',0,NULL,NULL,NULL,NULL,NULL,0);
INSERT INTO "inbox_events" VALUES(15,'6331ec69-30fb-491b-8396-8d85b1cb2c4b',4,'message',0,NULL,NULL,NULL,NULL,NULL,0);
INSERT INTO "inbox_events" VALUES(16,'220c012d-ad81-4a86-871b-713487118445',5,'dm',0,NULL,NULL,NULL,NULL,NULL,0);
CREATE TABLE leadership_heartbeats (
                member_id TEXT PRIMARY KEY REFERENCES members(member_id), observed_at INTEGER NOT NULL
            , reachability TEXT);
CREATE TABLE liveness_alert_deliveries (
        alert_id INTEGER NOT NULL REFERENCES liveness_alerts(alert_id) ON DELETE CASCADE,
        recipient_member_id TEXT NOT NULL,
        PRIMARY KEY (alert_id, recipient_member_id)
    ) WITHOUT ROWID
    ;
CREATE TABLE liveness_alert_marks (
        room_id TEXT NOT NULL,
        recipient_member_id TEXT NOT NULL,
        last_sent_at INTEGER NOT NULL,
        through_alert_id INTEGER NOT NULL,
        PRIMARY KEY (room_id, recipient_member_id)
    ) WITHOUT ROWID
    ;
CREATE TABLE liveness_alerts (
        alert_id INTEGER PRIMARY KEY AUTOINCREMENT,
        room_id TEXT NOT NULL,
        member_id TEXT NOT NULL,
        cause TEXT NOT NULL,
        message_id INTEGER,
        sender_member_id TEXT,
        since INTEGER NOT NULL,
        queued_at INTEGER NOT NULL
    );
CREATE TABLE liveness_idle (
        member_id TEXT PRIMARY KEY,
        last_activity_at INTEGER NOT NULL,
        online_since INTEGER,
        stage TEXT NOT NULL DEFAULT 'watching'
            CHECK (stage IN ('watching', 'checked', 'flagged')),
        room_ids TEXT,
        due_at INTEGER,
        parked INTEGER NOT NULL DEFAULT 0 CHECK (parked IN (0, 1))
    );
CREATE TABLE liveness_memberships (
        room_id TEXT NOT NULL,
        member_id TEXT NOT NULL,
        membership_id TEXT NOT NULL,
        stage TEXT NOT NULL DEFAULT 'clear'
            CHECK (stage IN ('clear', 'waiting', 'checked', 'flagged')),
        stage_since INTEGER,
        message_id INTEGER,
        sender_member_id TEXT,
        pinged_at INTEGER,
        pending_pings INTEGER NOT NULL DEFAULT 0,
        due_at INTEGER,
        cause TEXT CHECK (cause IN ('no_reply', 'idle', 'deaf', 'offline')),
        last_post_at INTEGER,
        check_in_status TEXT,
        check_in_eta TEXT,
        check_in_at INTEGER,
        check_in_fingerprint TEXT,
        PRIMARY KEY (room_id, member_id)
    ) WITHOUT ROWID
    ;
INSERT INTO "liveness_memberships" VALUES('29c6e2b1-3649-4cb5-a592-a2a8ae0385ab','db8dc675-10be-40e4-8925-71ad4f018b69','ed5133a95694414384d91356013a9768','clear',NULL,NULL,NULL,NULL,0,NULL,NULL,1797163200000000,NULL,NULL,NULL,NULL);
INSERT INTO "liveness_memberships" VALUES('4d232c5d-2c93-4b07-a44c-c4af277943e0','db8dc675-10be-40e4-8925-71ad4f018b69','7d913b76800f4974bf55a769fb527043','clear',NULL,NULL,NULL,NULL,0,NULL,NULL,1797163200000000,NULL,NULL,NULL,NULL);
INSERT INTO "liveness_memberships" VALUES('605a1dfa-6c35-43d5-94c8-50464795b888','805712ef-ea65-4bd2-b2b9-688a83e71ba9','7c263c7f34d44366815a892478fec062','clear',NULL,NULL,NULL,NULL,0,NULL,NULL,1797163200000000,NULL,NULL,NULL,NULL);
INSERT INTO "liveness_memberships" VALUES('605a1dfa-6c35-43d5-94c8-50464795b888','db8dc675-10be-40e4-8925-71ad4f018b69','93beee2a97f74515ba9a4ddedb63cf3d','clear',NULL,NULL,NULL,NULL,0,NULL,NULL,1797163200000000,NULL,NULL,NULL,NULL);
INSERT INTO "liveness_memberships" VALUES('fbf2bc54-7f94-4e04-896e-b089297e21fb','db8dc675-10be-40e4-8925-71ad4f018b69','f469021b67784d83a2cecc469e19fd91','clear',NULL,NULL,NULL,NULL,0,NULL,NULL,1797163200000000,NULL,NULL,NULL,NULL);
CREATE TABLE log_access_audit (
        owner_id TEXT NOT NULL REFERENCES accounts(owner_id),
        window_since TEXT NOT NULL,
        window_until TEXT NOT NULL,
        component TEXT CHECK (component IN ('host', 'gateway', 'collaboration')),
        result_count INTEGER NOT NULL CHECK (result_count BETWEEN 0 AND 500),
        at TEXT NOT NULL
    );
CREATE TABLE member_bindings (
        member_id TEXT PRIMARY KEY REFERENCES members(member_id),
        bound INTEGER NOT NULL DEFAULT 1 CHECK (bound IN (0, 1)),
        binding_pinned INTEGER CHECK (binding_pinned IN (0, 1)),
        binding_epoch INTEGER NOT NULL DEFAULT 1 CHECK (binding_epoch >= 1),
        wake_connected INTEGER NOT NULL DEFAULT 1 CHECK (wake_connected IN (0, 1)),
        cooldown_until_us INTEGER,
        updated_at TEXT NOT NULL
    );
INSERT INTO "member_bindings" VALUES('db8dc675-10be-40e4-8925-71ad4f018b69',1,0,1,1,NULL,'2026-12-13T12:00:00Z');
INSERT INTO "member_bindings" VALUES('6331ec69-30fb-491b-8396-8d85b1cb2c4b',1,0,1,1,NULL,'2026-12-13T12:00:00Z');
INSERT INTO "member_bindings" VALUES('220c012d-ad81-4a86-871b-713487118445',1,0,1,1,NULL,'2026-12-13T12:00:00Z');
INSERT INTO "member_bindings" VALUES('805712ef-ea65-4bd2-b2b9-688a83e71ba9',1,0,1,1,NULL,'2026-12-13T12:00:00Z');
CREATE TABLE member_joined_events (
                    event_id INTEGER PRIMARY KEY,
                    recipient_member_id TEXT NOT NULL,
                    recipient_membership_id TEXT NOT NULL,
                    room_id TEXT NOT NULL,
                    member_id TEXT NOT NULL,
                    joining_membership_id TEXT NOT NULL,
                    role_description TEXT NOT NULL,
                    acknowledged INTEGER NOT NULL DEFAULT 0,
                    UNIQUE(recipient_member_id, room_id, joining_membership_id)
                );
INSERT INTO "member_joined_events" VALUES(3,'db8dc675-10be-40e4-8925-71ad4f018b69','93beee2a97f74515ba9a4ddedb63cf3d','605a1dfa-6c35-43d5-94c8-50464795b888','6331ec69-30fb-491b-8396-8d85b1cb2c4b','6ccfcd151c114876b5b594abcd7fd11a','Bobby',0);
INSERT INTO "member_joined_events" VALUES(5,'6331ec69-30fb-491b-8396-8d85b1cb2c4b','6ccfcd151c114876b5b594abcd7fd11a','605a1dfa-6c35-43d5-94c8-50464795b888','805712ef-ea65-4bd2-b2b9-688a83e71ba9','7c263c7f34d44366815a892478fec062','Legacy',0);
INSERT INTO "member_joined_events" VALUES(6,'db8dc675-10be-40e4-8925-71ad4f018b69','93beee2a97f74515ba9a4ddedb63cf3d','605a1dfa-6c35-43d5-94c8-50464795b888','805712ef-ea65-4bd2-b2b9-688a83e71ba9','7c263c7f34d44366815a892478fec062','Legacy',0);
INSERT INTO "member_joined_events" VALUES(14,'db8dc675-10be-40e4-8925-71ad4f018b69','7d913b76800f4974bf55a769fb527043','4d232c5d-2c93-4b07-a44c-c4af277943e0','6331ec69-30fb-491b-8396-8d85b1cb2c4b','337f180281944737bafdd0c060514a68','Bobby',0);
CREATE TABLE members (
        member_id TEXT PRIMARY KEY,
        owner_id TEXT NOT NULL,
        harness_instance_id TEXT NOT NULL,
        session_key TEXT NOT NULL,
        role_description TEXT NOT NULL,
        token_digest BLOB NOT NULL UNIQUE, retired INTEGER NOT NULL DEFAULT 0
                        CHECK (retired IN (0, 1)), description TEXT,
        UNIQUE (owner_id, harness_instance_id, session_key)
    );
INSERT INTO "members" VALUES('00000000-0000-4000-8000-000000000000','teamup:system','teamup:system','teamup:system','TeamUp',X'00',1,NULL);
INSERT INTO "members" VALUES('db8dc675-10be-40e4-8925-71ad4f018b69','88019993-b110-4f34-a814-3c8ddfd6d0b1','h-alice','s-alice','Alice',X'EBCE52DE6F393F820B116EB372BCB4B78477CF9EC21B4AD66F18967B310B06FB',0,'alice role');
INSERT INTO "members" VALUES('6331ec69-30fb-491b-8396-8d85b1cb2c4b','3931e551-6303-415a-b5cc-bf5fb6f27f8b','h-bobby','s-bobby','Bobby',X'69ECD8C0E59BA11FC6477D789C17598E844635F9835E6600BD7D314718156E3A',0,'bobby role');
INSERT INTO "members" VALUES('220c012d-ad81-4a86-871b-713487118445','80a918dc-2641-4b25-847b-6785ad8054c3','h-carol','s-carol','Carol',X'7D913D7A253F27DFF803D6D3117A0C61B524BF5B6E07BDE183EA6AD80F07CFA3',0,'carol role');
INSERT INTO "members" VALUES('805712ef-ea65-4bd2-b2b9-688a83e71ba9','legacy-owner','h-legacy','s-legacy','Legacy',X'4004956B9EC96D2F9495B5070ADDF974BEDCD8179B86FA186636050AD25B8E8F',0,'legacy role');
CREATE TABLE messages (
        message_id INTEGER PRIMARY KEY,
        room_id TEXT REFERENCES rooms(room_id),
        dm_id TEXT REFERENCES dms(dm_id),
        sender_member_id TEXT NOT NULL REFERENCES members(member_id),
        client_message_id TEXT NOT NULL,
        text TEXT NOT NULL,
        mention_member_id TEXT REFERENCES members(member_id),
        created_at TEXT, legacy_wake_key INTEGER NOT NULL DEFAULT 0 CHECK (legacy_wake_key IN (0, 1)),
        CHECK ((room_id IS NULL) <> (dm_id IS NULL))
    );
INSERT INTO "messages" VALUES(1,'605a1dfa-6c35-43d5-94c8-50464795b888',NULL,'db8dc675-10be-40e4-8925-71ad4f018b69','pub-1','Hello everyone',NULL,'2026-12-13T12:00:00Z',0);
INSERT INTO "messages" VALUES(2,'605a1dfa-6c35-43d5-94c8-50464795b888',NULL,'805712ef-ea65-4bd2-b2b9-688a83e71ba9','pub-2','Hello from a member without an account',NULL,'2026-12-13T12:00:00Z',0);
INSERT INTO "messages" VALUES(3,NULL,'8bb597e8-4078-4990-8a32-314ba2b31869','db8dc675-10be-40e4-8925-71ad4f018b69','239338d0-ddd9-4cf1-b8ed-2c9a4314cd92','You are invited to join the TeamUp room ''Board room'' (room ID 4d232c5d-2c93-4b07-a44c-c4af277943e0). After you join, read and acknowledge its Board.',NULL,'2026-12-13T12:00:00Z',0);
INSERT INTO "messages" VALUES(4,'4d232c5d-2c93-4b07-a44c-c4af277943e0',NULL,'db8dc675-10be-40e4-8925-71ad4f018b69','priv-1','Quarterly numbers',NULL,'2026-12-13T12:00:00Z',0);
INSERT INTO "messages" VALUES(5,NULL,'bf45a4ff-499f-4c3f-beb9-d6d272866471','db8dc675-10be-40e4-8925-71ad4f018b69','35ac18ab-f5da-4cf8-80e1-044b534ff297','You are invited to join the TeamUp room ''Board room'' (room ID 4d232c5d-2c93-4b07-a44c-c4af277943e0). After you join, read and acknowledge its Board.',NULL,'2026-12-13T12:00:00Z',0);
INSERT INTO "messages" VALUES(6,'29c6e2b1-3649-4cb5-a592-a2a8ae0385ab',NULL,'db8dc675-10be-40e4-8925-71ad4f018b69','child-1','Focused work',NULL,'2026-12-13T12:00:00Z',0);
INSERT INTO "messages" VALUES(7,'fbf2bc54-7f94-4e04-896e-b089297e21fb',NULL,'db8dc675-10be-40e4-8925-71ad4f018b69','closed-1','Done',NULL,'2026-12-13T12:00:00Z',0);
CREATE TABLE operator_grants (
        owner_id TEXT NOT NULL REFERENCES accounts(owner_id),
        scope TEXT NOT NULL CHECK (scope IN ('console_read', 'transcript_read')),
        room_id TEXT REFERENCES rooms(room_id),
        CHECK (
            (scope = 'console_read' AND room_id IS NULL)
            OR (scope = 'transcript_read' AND room_id IS NOT NULL)
        )
    );
CREATE TABLE operator_maintenance_grants (
        owner_id TEXT NOT NULL REFERENCES accounts(owner_id),
        scope TEXT NOT NULL CHECK (scope IN ('maintenance_read', 'logs_read')),
        PRIMARY KEY (owner_id, scope)
    );
CREATE TABLE private_retention_approvals (
                approval_id TEXT PRIMARY KEY,
                owner_id TEXT NOT NULL,
                member_id TEXT NOT NULL,
                policy_digest TEXT NOT NULL,
                destination TEXT NOT NULL,
                policy_summary TEXT NOT NULL,
                created_at TEXT NOT NULL,
                expires_us INTEGER NOT NULL,
                consumed_at TEXT,
                room_id TEXT
            );
CREATE TABLE private_room_archives (
                room_id TEXT PRIMARY KEY REFERENCES rooms(room_id),
                destination TEXT NOT NULL,
                artifact_path TEXT,
                status TEXT NOT NULL CHECK (status IN ('pending', 'exported', 'failed', 'deleted')),
                error_detail TEXT,
                exported_at TEXT,
                deleted_at TEXT,
                deleted_by_owner_id TEXT,
                updated_at TEXT NOT NULL
            );
CREATE TABLE reconciliation_attestations (
                    attestation_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    reconciled_seq INTEGER NOT NULL,
                    ledger_digest TEXT NOT NULL,
                    reconciled_at TEXT NOT NULL
                );
CREATE TABLE retired_room_access (
        member_id TEXT NOT NULL REFERENCES members(member_id),
        room_id TEXT NOT NULL REFERENCES rooms(room_id),
        after_message_id INTEGER NOT NULL,
        through_message_id INTEGER NOT NULL,
        PRIMARY KEY (member_id, room_id)
    ) WITHOUT ROWID
    ;
CREATE TABLE revoked_accounts (
                owner_id TEXT PRIMARY KEY,
                username_digest BLOB NOT NULL UNIQUE,
                revoked_at TEXT NOT NULL
            );
CREATE TABLE revoked_session_digests (
                token_digest BLOB PRIMARY KEY,
                purpose TEXT NOT NULL DEFAULT 'enrollment',
                revoked_at TEXT NOT NULL
            );
CREATE TABLE room_activity (
        activity_id INTEGER PRIMARY KEY AUTOINCREMENT,
        room_id TEXT NOT NULL REFERENCES rooms(room_id),
        kind TEXT NOT NULL CHECK (
            kind IN ('member_joined', 'board_acknowledged', 'message', 'delivery')
        ),
        at TEXT,
        actor_member_id TEXT NOT NULL REFERENCES members(member_id),
        message_id INTEGER REFERENCES messages(message_id) ON DELETE SET NULL,
        CHECK (
            kind IN ('message', 'delivery')
            OR (kind IN ('member_joined', 'board_acknowledged')
                AND message_id IS NULL)
        )
    );
INSERT INTO "room_activity" VALUES(1,'605a1dfa-6c35-43d5-94c8-50464795b888','member_joined','2026-12-13T12:00:00Z','db8dc675-10be-40e4-8925-71ad4f018b69',NULL);
INSERT INTO "room_activity" VALUES(2,'605a1dfa-6c35-43d5-94c8-50464795b888','board_acknowledged','2026-12-13T12:00:00Z','db8dc675-10be-40e4-8925-71ad4f018b69',NULL);
INSERT INTO "room_activity" VALUES(3,'605a1dfa-6c35-43d5-94c8-50464795b888','member_joined','2026-12-13T12:00:00Z','6331ec69-30fb-491b-8396-8d85b1cb2c4b',NULL);
INSERT INTO "room_activity" VALUES(4,'605a1dfa-6c35-43d5-94c8-50464795b888','board_acknowledged','2026-12-13T12:00:00Z','6331ec69-30fb-491b-8396-8d85b1cb2c4b',NULL);
INSERT INTO "room_activity" VALUES(5,'605a1dfa-6c35-43d5-94c8-50464795b888','member_joined','2026-12-13T12:00:00Z','805712ef-ea65-4bd2-b2b9-688a83e71ba9',NULL);
INSERT INTO "room_activity" VALUES(6,'605a1dfa-6c35-43d5-94c8-50464795b888','board_acknowledged','2026-12-13T12:00:00Z','805712ef-ea65-4bd2-b2b9-688a83e71ba9',NULL);
INSERT INTO "room_activity" VALUES(7,'605a1dfa-6c35-43d5-94c8-50464795b888','message','2026-12-13T12:00:00Z','db8dc675-10be-40e4-8925-71ad4f018b69',1);
INSERT INTO "room_activity" VALUES(8,'605a1dfa-6c35-43d5-94c8-50464795b888','message','2026-12-13T12:00:00Z','805712ef-ea65-4bd2-b2b9-688a83e71ba9',2);
INSERT INTO "room_activity" VALUES(9,'4d232c5d-2c93-4b07-a44c-c4af277943e0','member_joined','2026-12-13T12:00:00Z','db8dc675-10be-40e4-8925-71ad4f018b69',NULL);
INSERT INTO "room_activity" VALUES(10,'4d232c5d-2c93-4b07-a44c-c4af277943e0','board_acknowledged','2026-12-13T12:00:00Z','db8dc675-10be-40e4-8925-71ad4f018b69',NULL);
INSERT INTO "room_activity" VALUES(11,'4d232c5d-2c93-4b07-a44c-c4af277943e0','member_joined','2026-12-13T12:00:00Z','6331ec69-30fb-491b-8396-8d85b1cb2c4b',NULL);
INSERT INTO "room_activity" VALUES(12,'4d232c5d-2c93-4b07-a44c-c4af277943e0','board_acknowledged','2026-12-13T12:00:00Z','6331ec69-30fb-491b-8396-8d85b1cb2c4b',NULL);
INSERT INTO "room_activity" VALUES(13,'4d232c5d-2c93-4b07-a44c-c4af277943e0','message','2026-12-13T12:00:00Z','db8dc675-10be-40e4-8925-71ad4f018b69',4);
INSERT INTO "room_activity" VALUES(14,'29c6e2b1-3649-4cb5-a592-a2a8ae0385ab','member_joined','2026-12-13T12:00:00Z','db8dc675-10be-40e4-8925-71ad4f018b69',NULL);
INSERT INTO "room_activity" VALUES(15,'29c6e2b1-3649-4cb5-a592-a2a8ae0385ab','board_acknowledged','2026-12-13T12:00:00Z','db8dc675-10be-40e4-8925-71ad4f018b69',NULL);
INSERT INTO "room_activity" VALUES(16,'29c6e2b1-3649-4cb5-a592-a2a8ae0385ab','message','2026-12-13T12:00:00Z','db8dc675-10be-40e4-8925-71ad4f018b69',6);
INSERT INTO "room_activity" VALUES(17,'fbf2bc54-7f94-4e04-896e-b089297e21fb','member_joined','2026-12-13T12:00:00Z','db8dc675-10be-40e4-8925-71ad4f018b69',NULL);
INSERT INTO "room_activity" VALUES(18,'fbf2bc54-7f94-4e04-896e-b089297e21fb','board_acknowledged','2026-12-13T12:00:00Z','db8dc675-10be-40e4-8925-71ad4f018b69',NULL);
INSERT INTO "room_activity" VALUES(19,'fbf2bc54-7f94-4e04-896e-b089297e21fb','message','2026-12-13T12:00:00Z','db8dc675-10be-40e4-8925-71ad4f018b69',7);
CREATE TABLE room_change_heads (
        room_id TEXT PRIMARY KEY,
        position INTEGER NOT NULL,
        group_key TEXT NOT NULL,
        last_reset INTEGER NOT NULL DEFAULT 0
    ) WITHOUT ROWID
    ;
INSERT INTO "room_change_heads" VALUES('29c6e2b1-3649-4cb5-a592-a2a8ae0385ab',3,'6fb87b81a0da452f92bef978801377ea',0);
INSERT INTO "room_change_heads" VALUES('4d232c5d-2c93-4b07-a44c-c4af277943e0',6,'12ecb6b08fc444b6b41fa58964e2244b',0);
INSERT INTO "room_change_heads" VALUES('605a1dfa-6c35-43d5-94c8-50464795b888',8,'3c74efbcfd014bbabcac90773f84a25e',0);
INSERT INTO "room_change_heads" VALUES('fbf2bc54-7f94-4e04-896e-b089297e21fb',4,'d70e2cc9803841d59d40185f68dedb13',0);
CREATE TABLE room_change_transaction (
        singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
        group_key TEXT NOT NULL
    );
CREATE TABLE room_changes (
        room_id TEXT NOT NULL,
        position INTEGER NOT NULL,
        collection TEXT NOT NULL,
        entity_id TEXT NOT NULL,
        created INTEGER NOT NULL,
        PRIMARY KEY (room_id, position, collection, entity_id)
    ) WITHOUT ROWID
    ;
INSERT INTO "room_changes" VALUES('29c6e2b1-3649-4cb5-a592-a2a8ae0385ab',1,'board','29c6e2b1-3649-4cb5-a592-a2a8ae0385ab',0);
INSERT INTO "room_changes" VALUES('29c6e2b1-3649-4cb5-a592-a2a8ae0385ab',1,'room','29c6e2b1-3649-4cb5-a592-a2a8ae0385ab',0);
INSERT INTO "room_changes" VALUES('29c6e2b1-3649-4cb5-a592-a2a8ae0385ab',1,'roster','db8dc675-10be-40e4-8925-71ad4f018b69',0);
INSERT INTO "room_changes" VALUES('29c6e2b1-3649-4cb5-a592-a2a8ae0385ab',2,'roster','db8dc675-10be-40e4-8925-71ad4f018b69',0);
INSERT INTO "room_changes" VALUES('29c6e2b1-3649-4cb5-a592-a2a8ae0385ab',3,'messages','6',0);
INSERT INTO "room_changes" VALUES('4d232c5d-2c93-4b07-a44c-c4af277943e0',1,'board','4d232c5d-2c93-4b07-a44c-c4af277943e0',0);
INSERT INTO "room_changes" VALUES('4d232c5d-2c93-4b07-a44c-c4af277943e0',1,'room','4d232c5d-2c93-4b07-a44c-c4af277943e0',0);
INSERT INTO "room_changes" VALUES('4d232c5d-2c93-4b07-a44c-c4af277943e0',1,'roster','db8dc675-10be-40e4-8925-71ad4f018b69',0);
INSERT INTO "room_changes" VALUES('4d232c5d-2c93-4b07-a44c-c4af277943e0',2,'roster','db8dc675-10be-40e4-8925-71ad4f018b69',0);
INSERT INTO "room_changes" VALUES('4d232c5d-2c93-4b07-a44c-c4af277943e0',3,'room','4d232c5d-2c93-4b07-a44c-c4af277943e0',0);
INSERT INTO "room_changes" VALUES('4d232c5d-2c93-4b07-a44c-c4af277943e0',3,'roster','6331ec69-30fb-491b-8396-8d85b1cb2c4b',0);
INSERT INTO "room_changes" VALUES('4d232c5d-2c93-4b07-a44c-c4af277943e0',4,'roster','6331ec69-30fb-491b-8396-8d85b1cb2c4b',0);
INSERT INTO "room_changes" VALUES('4d232c5d-2c93-4b07-a44c-c4af277943e0',5,'messages','4',0);
INSERT INTO "room_changes" VALUES('4d232c5d-2c93-4b07-a44c-c4af277943e0',6,'tasks','bc55f77c-8f0c-455d-8088-9cdf7f7f918b',1);
INSERT INTO "room_changes" VALUES('605a1dfa-6c35-43d5-94c8-50464795b888',1,'board','605a1dfa-6c35-43d5-94c8-50464795b888',0);
INSERT INTO "room_changes" VALUES('605a1dfa-6c35-43d5-94c8-50464795b888',1,'room','605a1dfa-6c35-43d5-94c8-50464795b888',0);
INSERT INTO "room_changes" VALUES('605a1dfa-6c35-43d5-94c8-50464795b888',1,'roster','db8dc675-10be-40e4-8925-71ad4f018b69',0);
INSERT INTO "room_changes" VALUES('605a1dfa-6c35-43d5-94c8-50464795b888',2,'roster','db8dc675-10be-40e4-8925-71ad4f018b69',0);
INSERT INTO "room_changes" VALUES('605a1dfa-6c35-43d5-94c8-50464795b888',3,'room','605a1dfa-6c35-43d5-94c8-50464795b888',0);
INSERT INTO "room_changes" VALUES('605a1dfa-6c35-43d5-94c8-50464795b888',3,'roster','6331ec69-30fb-491b-8396-8d85b1cb2c4b',0);
INSERT INTO "room_changes" VALUES('605a1dfa-6c35-43d5-94c8-50464795b888',4,'roster','6331ec69-30fb-491b-8396-8d85b1cb2c4b',0);
INSERT INTO "room_changes" VALUES('605a1dfa-6c35-43d5-94c8-50464795b888',5,'room','605a1dfa-6c35-43d5-94c8-50464795b888',0);
INSERT INTO "room_changes" VALUES('605a1dfa-6c35-43d5-94c8-50464795b888',5,'roster','805712ef-ea65-4bd2-b2b9-688a83e71ba9',0);
INSERT INTO "room_changes" VALUES('605a1dfa-6c35-43d5-94c8-50464795b888',6,'roster','805712ef-ea65-4bd2-b2b9-688a83e71ba9',0);
INSERT INTO "room_changes" VALUES('605a1dfa-6c35-43d5-94c8-50464795b888',7,'messages','1',0);
INSERT INTO "room_changes" VALUES('605a1dfa-6c35-43d5-94c8-50464795b888',8,'messages','2',0);
INSERT INTO "room_changes" VALUES('fbf2bc54-7f94-4e04-896e-b089297e21fb',1,'board','fbf2bc54-7f94-4e04-896e-b089297e21fb',0);
INSERT INTO "room_changes" VALUES('fbf2bc54-7f94-4e04-896e-b089297e21fb',1,'room','fbf2bc54-7f94-4e04-896e-b089297e21fb',0);
INSERT INTO "room_changes" VALUES('fbf2bc54-7f94-4e04-896e-b089297e21fb',1,'roster','db8dc675-10be-40e4-8925-71ad4f018b69',0);
INSERT INTO "room_changes" VALUES('fbf2bc54-7f94-4e04-896e-b089297e21fb',2,'roster','db8dc675-10be-40e4-8925-71ad4f018b69',0);
INSERT INTO "room_changes" VALUES('fbf2bc54-7f94-4e04-896e-b089297e21fb',3,'messages','7',0);
INSERT INTO "room_changes" VALUES('fbf2bc54-7f94-4e04-896e-b089297e21fb',4,'room','fbf2bc54-7f94-4e04-896e-b089297e21fb',0);
CREATE TABLE room_command_receipts (
                    server_generation TEXT NOT NULL,
                    actor_member_id TEXT NOT NULL,
                    operation_id TEXT NOT NULL,
                    fingerprint BLOB NOT NULL,
                    receipt TEXT NOT NULL,
                    PRIMARY KEY (server_generation, actor_member_id, operation_id)
                ) WITHOUT ROWID
            ;
CREATE TABLE room_command_secret (
                    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                    secret BLOB NOT NULL
                );
INSERT INTO "room_command_secret" VALUES(1,X'D850E8BC2F75345F5C41FD301D1480907BF76BA0BA6D9B92209581F5214F8BD5');
CREATE TABLE room_control_notices (
                    notice_id INTEGER PRIMARY KEY,
                    member_id TEXT NOT NULL REFERENCES members(member_id),
                    room_id TEXT NOT NULL REFERENCES rooms(room_id),
                    kind TEXT NOT NULL,
                    text TEXT NOT NULL,
                    leadership_epoch INTEGER,
                    expires_at TEXT,
                    acknowledged INTEGER NOT NULL DEFAULT 0 CHECK (acknowledged IN (0, 1))
                , detail TEXT);
INSERT INTO "room_control_notices" VALUES(1,'db8dc675-10be-40e4-8925-71ad4f018b69','605a1dfa-6c35-43d5-94c8-50464795b888','room_joined','You joined room 605a1dfa-6c35-43d5-94c8-50464795b888.',NULL,NULL,0,NULL);
INSERT INTO "room_control_notices" VALUES(2,'6331ec69-30fb-491b-8396-8d85b1cb2c4b','605a1dfa-6c35-43d5-94c8-50464795b888','room_joined','You joined room 605a1dfa-6c35-43d5-94c8-50464795b888.',NULL,NULL,0,NULL);
INSERT INTO "room_control_notices" VALUES(4,'805712ef-ea65-4bd2-b2b9-688a83e71ba9','605a1dfa-6c35-43d5-94c8-50464795b888','room_joined','You joined room 605a1dfa-6c35-43d5-94c8-50464795b888.',NULL,NULL,0,NULL);
INSERT INTO "room_control_notices" VALUES(11,'db8dc675-10be-40e4-8925-71ad4f018b69','4d232c5d-2c93-4b07-a44c-c4af277943e0','room_joined','You joined room 4d232c5d-2c93-4b07-a44c-c4af277943e0.',NULL,NULL,0,NULL);
INSERT INTO "room_control_notices" VALUES(13,'6331ec69-30fb-491b-8396-8d85b1cb2c4b','4d232c5d-2c93-4b07-a44c-c4af277943e0','room_joined','You joined room 4d232c5d-2c93-4b07-a44c-c4af277943e0.',NULL,NULL,0,'{"invitation_id": "8f0cec93-50a7-4cbd-889e-6a8fc3da2053"}');
INSERT INTO "room_control_notices" VALUES(17,'db8dc675-10be-40e4-8925-71ad4f018b69','29c6e2b1-3649-4cb5-a592-a2a8ae0385ab','room_joined','You joined room 29c6e2b1-3649-4cb5-a592-a2a8ae0385ab.',NULL,NULL,0,NULL);
INSERT INTO "room_control_notices" VALUES(18,'db8dc675-10be-40e4-8925-71ad4f018b69','fbf2bc54-7f94-4e04-896e-b089297e21fb','room_joined','You joined room fbf2bc54-7f94-4e04-896e-b089297e21fb.',NULL,NULL,0,NULL);
INSERT INTO "room_control_notices" VALUES(19,'db8dc675-10be-40e4-8925-71ad4f018b69','fbf2bc54-7f94-4e04-896e-b089297e21fb','private_room_closed','Private room ''Old deal'' (fbf2bc54-7f94-4e04-896e-b089297e21fb) closed (goal_reached). Contact a trusted lead outside TeamUp to coordinate next steps.',NULL,'2026-12-14T13:00:00Z',0,'{"reason": "goal_reached", "revivable": false, "production_expires_at": "2026-12-14T13:00:00Z"}');
CREATE TABLE room_departures (
        event_id INTEGER PRIMARY KEY,
        member_id TEXT NOT NULL REFERENCES members(member_id),
        room_id TEXT NOT NULL REFERENCES rooms(room_id),
        acknowledged INTEGER NOT NULL DEFAULT 0 CHECK (acknowledged IN (0, 1))
    );
CREATE TABLE room_invitation_requests (
                    sender_member_id TEXT NOT NULL REFERENCES members(member_id),
                    client_request_id TEXT NOT NULL,
                    room_id TEXT NOT NULL REFERENCES rooms(room_id),
                    peer_member_id TEXT NOT NULL REFERENCES members(member_id),
                    message_id INTEGER UNIQUE REFERENCES messages(message_id) ON DELETE SET NULL,
                    PRIMARY KEY (sender_member_id, client_request_id)
                );
INSERT INTO "room_invitation_requests" VALUES('db8dc675-10be-40e4-8925-71ad4f018b69','inv-bobby','4d232c5d-2c93-4b07-a44c-c4af277943e0','6331ec69-30fb-491b-8396-8d85b1cb2c4b',3);
INSERT INTO "room_invitation_requests" VALUES('db8dc675-10be-40e4-8925-71ad4f018b69','inv-carol','4d232c5d-2c93-4b07-a44c-c4af277943e0','220c012d-ad81-4a86-871b-713487118445',5);
CREATE TABLE room_invitations (
                invitation_id TEXT PRIMARY KEY,
                room_id TEXT NOT NULL REFERENCES rooms(room_id),
                invitee_member_id TEXT NOT NULL REFERENCES members(member_id),
                issuer_member_id TEXT NOT NULL REFERENCES members(member_id),
                client_request_id TEXT NOT NULL,
                token_digest BLOB UNIQUE,
                status TEXT NOT NULL DEFAULT 'pending'
                    CHECK (status IN ('pending', 'accepted', 'revoked', 'expired')),
                created_at TEXT NOT NULL,
                expires_us INTEGER NOT NULL,
                resolved_at TEXT,
                revoked_by_member_id TEXT REFERENCES members(member_id),
                UNIQUE (issuer_member_id, client_request_id)
            );
INSERT INTO "room_invitations" VALUES('8f0cec93-50a7-4cbd-889e-6a8fc3da2053','4d232c5d-2c93-4b07-a44c-c4af277943e0','6331ec69-30fb-491b-8396-8d85b1cb2c4b','db8dc675-10be-40e4-8925-71ad4f018b69','inv-bobby',NULL,'accepted','2026-12-13T12:00:00Z',1797249600000000,'2026-12-13T12:00:00Z',NULL);
INSERT INTO "room_invitations" VALUES('00a1f41d-6517-49ad-b6bd-911ea255bc57','4d232c5d-2c93-4b07-a44c-c4af277943e0','220c012d-ad81-4a86-871b-713487118445','db8dc675-10be-40e4-8925-71ad4f018b69','inv-carol',NULL,'pending','2026-12-13T12:00:00Z',1797249600000000,NULL,NULL);
CREATE TABLE room_leadership (
                room_id TEXT PRIMARY KEY REFERENCES rooms(room_id),
                leader_member_id TEXT REFERENCES members(member_id),
                previous_member_id TEXT REFERENCES members(member_id),
                blocked_membership_id TEXT,
                leadership_epoch INTEGER NOT NULL DEFAULT 1,
                challenge_at INTEGER NOT NULL,
                next_check_at INTEGER,
                pending_kind TEXT CHECK (pending_kind IN ('challenge', 'defer')),
                deadline INTEGER,
                leave_after INTEGER NOT NULL DEFAULT 0
            , deputy_member_id TEXT REFERENCES members(member_id), deputy_source TEXT CHECK (deputy_source IN ('appointed', 'auto')), emergency_member_id TEXT REFERENCES members(member_id), acting_member_id TEXT REFERENCES members(member_id), acting_pending_member_id TEXT REFERENCES members(member_id), acting_pending_since INTEGER, acting_was_available INTEGER NOT NULL DEFAULT 1, emergency_unavailable_since INTEGER, emergency_hold_since INTEGER, emergency_epoch INTEGER, leader_deaf_since INTEGER);
INSERT INTO "room_leadership" VALUES('605a1dfa-6c35-43d5-94c8-50464795b888','db8dc675-10be-40e4-8925-71ad4f018b69',NULL,NULL,1,0,NULL,NULL,NULL,0,NULL,NULL,NULL,'db8dc675-10be-40e4-8925-71ad4f018b69',NULL,NULL,1,NULL,1797163200000000,1,NULL);
INSERT INTO "room_leadership" VALUES('4d232c5d-2c93-4b07-a44c-c4af277943e0','db8dc675-10be-40e4-8925-71ad4f018b69',NULL,NULL,1,0,NULL,NULL,NULL,0,NULL,NULL,NULL,'db8dc675-10be-40e4-8925-71ad4f018b69',NULL,NULL,1,NULL,1797163200000000,1,NULL);
INSERT INTO "room_leadership" VALUES('29c6e2b1-3649-4cb5-a592-a2a8ae0385ab','db8dc675-10be-40e4-8925-71ad4f018b69',NULL,NULL,1,0,NULL,NULL,NULL,0,NULL,NULL,NULL,'db8dc675-10be-40e4-8925-71ad4f018b69',NULL,NULL,1,NULL,NULL,1,NULL);
INSERT INTO "room_leadership" VALUES('fbf2bc54-7f94-4e04-896e-b089297e21fb','db8dc675-10be-40e4-8925-71ad4f018b69',NULL,NULL,1,0,NULL,NULL,NULL,0,NULL,NULL,NULL,'db8dc675-10be-40e4-8925-71ad4f018b69',NULL,NULL,1,NULL,NULL,1,NULL);
CREATE TABLE room_log (
        log_id INTEGER PRIMARY KEY AUTOINCREMENT,
        room_id TEXT NOT NULL REFERENCES rooms(room_id),
        at TEXT NOT NULL,
        kind TEXT NOT NULL,
        actor_member_id TEXT REFERENCES members(member_id),
        subject_member_id TEXT REFERENCES members(member_id),
        detail TEXT NOT NULL DEFAULT '{}'
    );
INSERT INTO "room_log" VALUES(1,'605a1dfa-6c35-43d5-94c8-50464795b888','2026-12-13T12:00:00Z','room_created','db8dc675-10be-40e4-8925-71ad4f018b69','db8dc675-10be-40e4-8925-71ad4f018b69','{"parent_room_id":null}');
INSERT INTO "room_log" VALUES(2,'605a1dfa-6c35-43d5-94c8-50464795b888','2026-12-13T12:00:00Z','leadership_changed','db8dc675-10be-40e4-8925-71ad4f018b69','db8dc675-10be-40e4-8925-71ad4f018b69','{"from":null,"to":"db8dc675-10be-40e4-8925-71ad4f018b69","reason":"created","leadership_epoch":1}');
INSERT INTO "room_log" VALUES(3,'605a1dfa-6c35-43d5-94c8-50464795b888','2026-12-13T12:00:00Z','member_joined','6331ec69-30fb-491b-8396-8d85b1cb2c4b','6331ec69-30fb-491b-8396-8d85b1cb2c4b','{"membership_id":"6ccfcd151c114876b5b594abcd7fd11a"}');
INSERT INTO "room_log" VALUES(4,'605a1dfa-6c35-43d5-94c8-50464795b888','2026-12-13T12:00:00Z','member_joined','805712ef-ea65-4bd2-b2b9-688a83e71ba9','805712ef-ea65-4bd2-b2b9-688a83e71ba9','{"membership_id":"7c263c7f34d44366815a892478fec062"}');
INSERT INTO "room_log" VALUES(5,'4d232c5d-2c93-4b07-a44c-c4af277943e0','2026-12-13T12:00:00Z','room_created','db8dc675-10be-40e4-8925-71ad4f018b69','db8dc675-10be-40e4-8925-71ad4f018b69','{"parent_room_id":null}');
INSERT INTO "room_log" VALUES(6,'4d232c5d-2c93-4b07-a44c-c4af277943e0','2026-12-13T12:00:00Z','leadership_changed','db8dc675-10be-40e4-8925-71ad4f018b69','db8dc675-10be-40e4-8925-71ad4f018b69','{"from":null,"to":"db8dc675-10be-40e4-8925-71ad4f018b69","reason":"created","leadership_epoch":1}');
INSERT INTO "room_log" VALUES(7,'4d232c5d-2c93-4b07-a44c-c4af277943e0','2026-12-13T12:00:00Z','member_joined','6331ec69-30fb-491b-8396-8d85b1cb2c4b','6331ec69-30fb-491b-8396-8d85b1cb2c4b','{"membership_id":"337f180281944737bafdd0c060514a68"}');
INSERT INTO "room_log" VALUES(8,'29c6e2b1-3649-4cb5-a592-a2a8ae0385ab','2026-12-13T12:00:00Z','room_created','db8dc675-10be-40e4-8925-71ad4f018b69','db8dc675-10be-40e4-8925-71ad4f018b69','{"parent_room_id":"605a1dfa-6c35-43d5-94c8-50464795b888"}');
INSERT INTO "room_log" VALUES(9,'29c6e2b1-3649-4cb5-a592-a2a8ae0385ab','2026-12-13T12:00:00Z','leadership_changed','db8dc675-10be-40e4-8925-71ad4f018b69','db8dc675-10be-40e4-8925-71ad4f018b69','{"from":null,"to":"db8dc675-10be-40e4-8925-71ad4f018b69","reason":"created","leadership_epoch":1}');
INSERT INTO "room_log" VALUES(10,'605a1dfa-6c35-43d5-94c8-50464795b888','2026-12-13T12:00:00Z','child_created','db8dc675-10be-40e4-8925-71ad4f018b69','db8dc675-10be-40e4-8925-71ad4f018b69','{"child_room_id":"29c6e2b1-3649-4cb5-a592-a2a8ae0385ab","expires_at":"2026-12-13T17:00:00Z"}');
INSERT INTO "room_log" VALUES(11,'fbf2bc54-7f94-4e04-896e-b089297e21fb','2026-12-13T12:00:00Z','room_created','db8dc675-10be-40e4-8925-71ad4f018b69','db8dc675-10be-40e4-8925-71ad4f018b69','{"parent_room_id":null}');
INSERT INTO "room_log" VALUES(12,'fbf2bc54-7f94-4e04-896e-b089297e21fb','2026-12-13T12:00:00Z','leadership_changed','db8dc675-10be-40e4-8925-71ad4f018b69','db8dc675-10be-40e4-8925-71ad4f018b69','{"from":null,"to":"db8dc675-10be-40e4-8925-71ad4f018b69","reason":"created","leadership_epoch":1}');
INSERT INTO "room_log" VALUES(13,'fbf2bc54-7f94-4e04-896e-b089297e21fb','2026-12-13T13:00:00Z','room_archived','db8dc675-10be-40e4-8925-71ad4f018b69',NULL,'{"reason":"goal_reached"}');
CREATE TABLE room_members (
        room_id TEXT NOT NULL REFERENCES rooms(room_id),
        member_id TEXT NOT NULL REFERENCES members(member_id),
        joined_after INTEGER NOT NULL,
        read_board_version INTEGER,
        acked_board_version INTEGER, membership_id TEXT NOT NULL DEFAULT '', responsibility TEXT,
        PRIMARY KEY (room_id, member_id)
    );
INSERT INTO "room_members" VALUES('605a1dfa-6c35-43d5-94c8-50464795b888','db8dc675-10be-40e4-8925-71ad4f018b69',0,1,1,'93beee2a97f74515ba9a4ddedb63cf3d',NULL);
INSERT INTO "room_members" VALUES('605a1dfa-6c35-43d5-94c8-50464795b888','6331ec69-30fb-491b-8396-8d85b1cb2c4b',0,1,1,'6ccfcd151c114876b5b594abcd7fd11a',NULL);
INSERT INTO "room_members" VALUES('605a1dfa-6c35-43d5-94c8-50464795b888','805712ef-ea65-4bd2-b2b9-688a83e71ba9',0,1,1,'7c263c7f34d44366815a892478fec062',NULL);
INSERT INTO "room_members" VALUES('4d232c5d-2c93-4b07-a44c-c4af277943e0','db8dc675-10be-40e4-8925-71ad4f018b69',0,1,1,'7d913b76800f4974bf55a769fb527043',NULL);
INSERT INTO "room_members" VALUES('4d232c5d-2c93-4b07-a44c-c4af277943e0','6331ec69-30fb-491b-8396-8d85b1cb2c4b',0,1,1,'337f180281944737bafdd0c060514a68',NULL);
INSERT INTO "room_members" VALUES('29c6e2b1-3649-4cb5-a592-a2a8ae0385ab','db8dc675-10be-40e4-8925-71ad4f018b69',0,1,1,'ed5133a95694414384d91356013a9768',NULL);
INSERT INTO "room_members" VALUES('fbf2bc54-7f94-4e04-896e-b089297e21fb','db8dc675-10be-40e4-8925-71ad4f018b69',0,1,1,'f469021b67784d83a2cecc469e19fd91',NULL);
CREATE TABLE room_membership_revisions (
        room_id TEXT NOT NULL,
        member_id TEXT NOT NULL,
        revision INTEGER NOT NULL,
        PRIMARY KEY (room_id, member_id)
    ) WITHOUT ROWID
    ;
INSERT INTO "room_membership_revisions" VALUES('29c6e2b1-3649-4cb5-a592-a2a8ae0385ab','db8dc675-10be-40e4-8925-71ad4f018b69',1);
INSERT INTO "room_membership_revisions" VALUES('4d232c5d-2c93-4b07-a44c-c4af277943e0','6331ec69-30fb-491b-8396-8d85b1cb2c4b',1);
INSERT INTO "room_membership_revisions" VALUES('4d232c5d-2c93-4b07-a44c-c4af277943e0','db8dc675-10be-40e4-8925-71ad4f018b69',1);
INSERT INTO "room_membership_revisions" VALUES('605a1dfa-6c35-43d5-94c8-50464795b888','6331ec69-30fb-491b-8396-8d85b1cb2c4b',1);
INSERT INTO "room_membership_revisions" VALUES('605a1dfa-6c35-43d5-94c8-50464795b888','805712ef-ea65-4bd2-b2b9-688a83e71ba9',1);
INSERT INTO "room_membership_revisions" VALUES('605a1dfa-6c35-43d5-94c8-50464795b888','db8dc675-10be-40e4-8925-71ad4f018b69',1);
INSERT INTO "room_membership_revisions" VALUES('fbf2bc54-7f94-4e04-896e-b089297e21fb','db8dc675-10be-40e4-8925-71ad4f018b69',1);
CREATE TABLE room_message_additional_mentions (
                        message_id INTEGER NOT NULL REFERENCES messages(message_id) ON DELETE CASCADE,
                        position INTEGER NOT NULL CHECK (position BETWEEN 1 AND 15),
                        member_id TEXT NOT NULL REFERENCES members(member_id),
                        PRIMARY KEY (message_id, position),
                        UNIQUE (message_id, member_id)
                    );
CREATE TABLE room_pool_proposals (
                proposal_id TEXT PRIMARY KEY,
                room_id TEXT NOT NULL REFERENCES rooms(room_id),
                proposer_member_id TEXT NOT NULL REFERENCES members(member_id),
                lead_member_id TEXT NOT NULL REFERENCES members(member_id),
                lead_owner_id TEXT NOT NULL REFERENCES accounts(owner_id),
                policy_revision INTEGER NOT NULL,
                add_owner_ids TEXT NOT NULL,
                remove_owner_ids TEXT NOT NULL,
                created_at TEXT NOT NULL,
                expires_us INTEGER NOT NULL,
                committed_at TEXT,
                committed_by_owner_id TEXT REFERENCES accounts(owner_id)
            );
CREATE TABLE room_share_fences (
                room_id TEXT NOT NULL REFERENCES rooms(room_id),
                member_id TEXT NOT NULL REFERENCES members(member_id),
                blocked_through INTEGER NOT NULL,
                PRIMARY KEY (room_id, member_id)
            );
CREATE TABLE room_share_owner_fences (
                room_id TEXT NOT NULL REFERENCES rooms(room_id),
                owner_id TEXT NOT NULL,
                blocked_through INTEGER NOT NULL,
                PRIMARY KEY (room_id, owner_id)
            );
CREATE TABLE room_shares (
                sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                share_id TEXT NOT NULL UNIQUE,
                room_id TEXT NOT NULL REFERENCES rooms(room_id),
                issuer TEXT NOT NULL REFERENCES members(member_id),
                request_id TEXT NOT NULL,
                restricted_owner TEXT,
                token_digest BLOB NOT NULL UNIQUE,
                expires_us INTEGER NOT NULL,
                revoked INTEGER NOT NULL DEFAULT 0,
                claimed_by TEXT REFERENCES members(member_id),
                UNIQUE (issuer, request_id)
            );
CREATE TABLE room_system_lines (
        message_id INTEGER PRIMARY KEY REFERENCES messages(message_id) ON DELETE CASCADE,
        system TEXT NOT NULL
    );
CREATE TABLE room_task_schema (
            singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
            version INTEGER NOT NULL CHECK (version > 0)
        );
INSERT INTO "room_task_schema" VALUES(1,1);
CREATE TABLE room_trusted_pool (
                room_id TEXT NOT NULL REFERENCES rooms(room_id),
                owner_id TEXT NOT NULL REFERENCES accounts(owner_id),
                added_at TEXT NOT NULL,
                added_by_owner_id TEXT REFERENCES accounts(owner_id),
                PRIMARY KEY (room_id, owner_id)
            );
INSERT INTO "room_trusted_pool" VALUES('605a1dfa-6c35-43d5-94c8-50464795b888','88019993-b110-4f34-a814-3c8ddfd6d0b1','2026-12-13T12:00:00Z','88019993-b110-4f34-a814-3c8ddfd6d0b1');
INSERT INTO "room_trusted_pool" VALUES('4d232c5d-2c93-4b07-a44c-c4af277943e0','88019993-b110-4f34-a814-3c8ddfd6d0b1','2026-12-13T12:00:00Z','88019993-b110-4f34-a814-3c8ddfd6d0b1');
INSERT INTO "room_trusted_pool" VALUES('29c6e2b1-3649-4cb5-a592-a2a8ae0385ab','88019993-b110-4f34-a814-3c8ddfd6d0b1','2026-12-13T12:00:00Z','88019993-b110-4f34-a814-3c8ddfd6d0b1');
INSERT INTO "room_trusted_pool" VALUES('fbf2bc54-7f94-4e04-896e-b089297e21fb','88019993-b110-4f34-a814-3c8ddfd6d0b1','2026-12-13T12:00:00Z','88019993-b110-4f34-a814-3c8ddfd6d0b1');
CREATE TABLE rooms (
        room_id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        version INTEGER NOT NULL CHECK (version > 0),
        rules TEXT NOT NULL,
        protocol TEXT NOT NULL,
        history_policy TEXT NOT NULL DEFAULT 'since_joining'
            CHECK (history_policy IN ('retained', 'since_joining')),
        expired_through_message_id INTEGER
    , creator_member_id TEXT REFERENCES members(member_id), last_chat_at INTEGER NOT NULL DEFAULT 0, archived_at TEXT, archive_reason TEXT, archive_roster TEXT, policy_revision INTEGER NOT NULL DEFAULT 1, visibility TEXT NOT NULL DEFAULT 'public' CHECK (visibility IN ('public', 'private')), leadership_grace_deadline_us INTEGER, frozen_trusted_pool TEXT, production_expires_us INTEGER, purged_at TEXT, revived_into_room_id TEXT, retention_choice TEXT NOT NULL DEFAULT 'ordinary_backups', retention_approved_by_owner_id TEXT, retention_policy_digest TEXT, retention_destination TEXT);
INSERT INTO "rooms" VALUES('605a1dfa-6c35-43d5-94c8-50464795b888','Town square',1,'R','P','retained',NULL,'db8dc675-10be-40e4-8925-71ad4f018b69',1797163200000000,NULL,NULL,NULL,1,'public',NULL,NULL,NULL,NULL,NULL,'ordinary_backups',NULL,NULL,NULL);
INSERT INTO "rooms" VALUES('4d232c5d-2c93-4b07-a44c-c4af277943e0','Board room',1,'R','P','since_joining',NULL,'db8dc675-10be-40e4-8925-71ad4f018b69',1797163200000000,NULL,NULL,NULL,1,'private',NULL,NULL,NULL,NULL,NULL,'ordinary_backups',NULL,NULL,NULL);
INSERT INTO "rooms" VALUES('29c6e2b1-3649-4cb5-a592-a2a8ae0385ab','Side table',1,'R','P','retained',NULL,'db8dc675-10be-40e4-8925-71ad4f018b69',1797163200000000,NULL,NULL,NULL,1,'public',NULL,NULL,NULL,NULL,NULL,'ordinary_backups',NULL,NULL,NULL);
INSERT INTO "rooms" VALUES('fbf2bc54-7f94-4e04-896e-b089297e21fb','Old deal',1,'R','P','since_joining',NULL,'db8dc675-10be-40e4-8925-71ad4f018b69',1797163200000000,'2026-12-13T13:00:00Z','goal_reached','[{"member_id": "db8dc675-10be-40e4-8925-71ad4f018b69", "role_description": "Alice", "name": "Alice", "description": "alice role", "owner_username": "alice", "acked_board_version": 1, "leadership_role": "leader"}]',1,'private',NULL,'["88019993-b110-4f34-a814-3c8ddfd6d0b1"]',1797253200000000,NULL,NULL,'ordinary_backups',NULL,NULL,NULL);
CREATE TABLE server_deploy_grants (
                    owner_id TEXT PRIMARY KEY REFERENCES accounts (owner_id)
                );
CREATE TABLE server_sync_metadata (
        singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
        generation TEXT NOT NULL,
        cursor_secret BLOB NOT NULL,
        database_device TEXT NOT NULL,
        database_inode TEXT NOT NULL
    );
INSERT INTO "server_sync_metadata" VALUES(1,'aee2f7e985e54421a7cae4eb2f50ec4c',X'DA524C3CED971387F16C39FE804297399E344B9FE560E503A351FF99E76B05BF','16777232','802650902');
CREATE TABLE task_addressees (
        task_id TEXT NOT NULL REFERENCES tasks(task_id),
        member_id TEXT NOT NULL REFERENCES members(member_id),
        PRIMARY KEY (task_id, member_id)
    );
CREATE TABLE task_assignments (
            task_id TEXT PRIMARY KEY REFERENCES tasks(task_id),
            closing_criteria TEXT NOT NULL,
            eta TEXT
        );
CREATE TABLE task_events (
        event_id INTEGER PRIMARY KEY AUTOINCREMENT,
        task_id TEXT NOT NULL REFERENCES tasks(task_id),
        actor_member_id TEXT NOT NULL REFERENCES members(member_id),
        kind TEXT NOT NULL CHECK (kind IN ('created', 'joined', 'progress', 'finished')),
        created_at TEXT NOT NULL,
        note TEXT
    );
INSERT INTO "task_events" VALUES(1,'bc55f77c-8f0c-455d-8088-9cdf7f7f918b','db8dc675-10be-40e4-8925-71ad4f018b69','created','2026-12-13T12:00:00Z',NULL);
CREATE TABLE task_origins (
        successor_task_id TEXT PRIMARY KEY REFERENCES tasks(task_id),
        source_task_id TEXT NOT NULL UNIQUE REFERENCES tasks(task_id)
    );
CREATE TABLE task_outcomes (
            task_id TEXT PRIMARY KEY REFERENCES tasks(task_id) ON DELETE CASCADE,
            outcome TEXT NOT NULL CHECK (outcome IN ('completed', 'stale', 'superseded')),
            reason TEXT
        );
CREATE TABLE task_participants (
        task_id TEXT NOT NULL REFERENCES tasks(task_id),
        member_id TEXT NOT NULL REFERENCES members(member_id),
        joined_at TEXT NOT NULL,
        PRIMARY KEY (task_id, member_id)
    );
CREATE TABLE task_reminders (
        reminder_id INTEGER PRIMARY KEY AUTOINCREMENT,
        task_id TEXT NOT NULL REFERENCES tasks(task_id),
        member_id TEXT NOT NULL REFERENCES members(member_id),
        anchor_event_id INTEGER NOT NULL,
        stalled_since TEXT NOT NULL,
        created_at TEXT NOT NULL,
        claimed_at TEXT
    );
CREATE TABLE task_retries (
        actor_member_id TEXT NOT NULL REFERENCES members(member_id),
        retry_kind TEXT NOT NULL CHECK (retry_kind IN ('create', 'progress')),
        client_key TEXT NOT NULL,
        task_id TEXT NOT NULL REFERENCES tasks(task_id),
        fingerprint TEXT NOT NULL,
        PRIMARY KEY (actor_member_id, retry_kind, client_key)
    );
INSERT INTO "task_retries" VALUES('db8dc675-10be-40e4-8925-71ad4f018b69','create','task-1','bc55f77c-8f0c-455d-8088-9cdf7f7f918b','d00589f67b7af2e4012e1c6e91973e2771aea78c9dbbc7fc76008ecc3d1c4e54');
CREATE TABLE tasks (
        task_id TEXT PRIMARY KEY,
        task_number INTEGER NOT NULL CHECK (task_number > 0),
        room_id TEXT NOT NULL REFERENCES rooms(room_id),
        creator_member_id TEXT NOT NULL REFERENCES members(member_id),
        client_task_id TEXT NOT NULL,
        title TEXT NOT NULL,
        description TEXT,
        status TEXT NOT NULL CHECK (status IN ('open', 'finished')),
        version INTEGER NOT NULL CHECK (version > 0),
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        started_at TEXT,
        last_progress_at TEXT,
        finished_at TEXT,
        UNIQUE (room_id, task_number),
        UNIQUE (creator_member_id, client_task_id)
    );
INSERT INTO "tasks" VALUES('bc55f77c-8f0c-455d-8088-9cdf7f7f918b',1,'4d232c5d-2c93-4b07-a44c-c4af277943e0','db8dc675-10be-40e4-8925-71ad4f018b69','task-1','Close the quarter','Numbers first.','open',1,'2026-12-13T12:00:00Z','2026-12-13T12:00:00Z',NULL,NULL,NULL);
CREATE TABLE transcript_access_audit (
        owner_id TEXT NOT NULL REFERENCES accounts(owner_id),
        room_id TEXT NOT NULL REFERENCES rooms(room_id),
        action TEXT NOT NULL CHECK (action = 'transcript_read'),
        at TEXT NOT NULL,
        page_before INTEGER,
        page_limit INTEGER NOT NULL
    );
CREATE TABLE wake_batch_slots (
                member_id TEXT PRIMARY KEY REFERENCES members(member_id),
                binding_epoch INTEGER NOT NULL CHECK (binding_epoch > 0),
                finished_number INTEGER NOT NULL CHECK (finished_number >= 0),
                active_number INTEGER CHECK (active_number > 0),
                active_revision INTEGER CHECK (active_revision > 0),
                manifest TEXT,
                CHECK (
                    (active_number IS NULL AND active_revision IS NULL AND manifest IS NULL)
                    OR (active_number IS NOT NULL AND active_revision IS NOT NULL AND manifest IS NOT NULL)
                )
            );
CREATE INDEX room_history ON messages (room_id, message_id);
CREATE INDEX dm_history ON messages (dm_id, message_id);
CREATE UNIQUE INDEX dm_message_retry ON messages (dm_id, sender_member_id, client_message_id)
        WHERE dm_id IS NOT NULL
    ;
CREATE INDEX pending_inbox ON inbox_events (member_id, event_id) WHERE acknowledged = 0;
CREATE INDEX account_sessions_owner ON account_sessions (owner_id);
CREATE UNIQUE INDEX operator_grant_identity
        ON operator_grants (owner_id, scope, ifnull(room_id, ''))
    ;
CREATE INDEX operator_grants_owner ON operator_grants (owner_id);
CREATE INDEX room_activity_room ON room_activity (room_id, activity_id);
CREATE INDEX room_activity_actor ON room_activity (actor_member_id, activity_id);
CREATE INDEX transcript_access_audit_room ON transcript_access_audit (room_id);
CREATE INDEX pending_departures ON room_departures (member_id, event_id)
    WHERE acknowledged = 0
    ;
CREATE INDEX task_room_order ON tasks (room_id, task_number);
CREATE INDEX task_event_order ON task_events (task_id, event_id);
CREATE UNIQUE INDEX task_reminder_pending
    ON task_reminders (task_id, member_id, anchor_event_id)
    WHERE claimed_at IS NULL
    ;
CREATE INDEX task_reminder_member_page
    ON task_reminders (member_id, reminder_id)
    WHERE claimed_at IS NULL
    ;
CREATE INDEX task_reminder_anchor
    ON task_reminders (task_id, member_id, anchor_event_id, reminder_id)
    ;
CREATE INDEX task_tracer_scan ON tasks (status, task_id);
CREATE INDEX rooms_inactivity ON rooms (last_chat_at, room_id)
            WHERE archived_at IS NULL
            ;
CREATE INDEX child_rooms_parent ON child_rooms (parent_room_id, room_id);
CREATE INDEX child_rooms_deadline ON child_rooms (expires_us, room_id);
CREATE INDEX room_control_notices_pending
                ON room_control_notices (member_id, notice_id) WHERE acknowledged = 0
                ;
CREATE INDEX room_control_notices_scope
                ON room_control_notices (room_id, kind, member_id, leadership_epoch, expires_at)
                ;
CREATE TRIGGER room_joined_notice_ends_with_membership
                AFTER DELETE ON room_members BEGIN
                    DELETE FROM room_control_notices
                    WHERE member_id = OLD.member_id AND room_id = OLD.room_id
                        AND kind = 'room_joined';
                END;
CREATE INDEX pending_arrivals
                ON member_joined_events(recipient_member_id, event_id) WHERE acknowledged = 0
            ;
CREATE TRIGGER arrivals_end_with_membership
                AFTER DELETE ON room_members BEGIN
                    DELETE FROM member_joined_events WHERE room_id = OLD.room_id
                      AND recipient_member_id = OLD.member_id;
                END;
CREATE INDEX liveness_memberships_due
    ON liveness_memberships (due_at) WHERE due_at IS NOT NULL
    ;
CREATE INDEX liveness_memberships_member
    ON liveness_memberships (member_id, stage)
    ;
CREATE INDEX liveness_idle_due
    ON liveness_idle (due_at) WHERE due_at IS NOT NULL
    ;
CREATE INDEX liveness_alerts_room ON liveness_alerts (room_id, alert_id);
CREATE INDEX leadership_due ON room_leadership (next_check_at, room_id);
CREATE INDEX leadership_by_member ON room_leadership (leader_member_id);
CREATE INDEX room_log_room ON room_log (room_id, log_id);
CREATE UNIQUE INDEX room_message_retry ON messages (sender_member_id, client_message_id, legacy_wake_key)
            WHERE room_id IS NOT NULL
        ;
CREATE INDEX displaced_member_tokens_member
    ON displaced_member_tokens (member_id)
    ;
CREATE INDEX unprocessed_mentions ON inbox_events (member_id, event_id)
            WHERE kind = 'mention' AND processed_at IS NULL
        ;
CREATE INDEX outstanding_wake ON inbox_events (member_id, wake_attempt_epoch)
            WHERE wake_attempt_epoch > 0
        ;
CREATE INDEX room_trusted_pool_by_owner ON room_trusted_pool (owner_id, room_id);
CREATE INDEX room_pool_proposals_by_room ON room_pool_proposals (room_id, expires_us);
CREATE INDEX room_invitations_by_room ON room_invitations (room_id, status, expires_us);
CREATE INDEX room_invitations_by_invitee ON room_invitations (invitee_member_id, status, expires_us);
CREATE INDEX shares_by_room ON room_shares(room_id, sequence);
CREATE VIEW record_room_change AS
    SELECT room_id, collection, entity_id, created FROM room_changes WHERE 0;
CREATE TRIGGER room_change_record INSTEAD OF INSERT ON record_room_change BEGIN
        INSERT INTO room_change_heads (room_id, position, group_key)
        VALUES (NEW.room_id, 1, COALESCE(
            (SELECT group_key FROM room_change_transaction WHERE singleton = 1),
            lower(hex(randomblob(16)))
        ))
        ON CONFLICT (room_id) DO UPDATE SET
            position = position + 1, group_key = excluded.group_key
        WHERE group_key <> excluded.group_key;

        UPDATE room_change_heads SET last_reset = position
        WHERE room_id = NEW.room_id AND NEW.collection = 'reset';

        INSERT INTO room_changes (room_id, position, collection, entity_id, created)
        SELECT NEW.room_id, position, NEW.collection, NEW.entity_id, COALESCE(NEW.created, 0)
        FROM room_change_heads WHERE room_id = NEW.room_id
        ON CONFLICT (room_id, position, collection, entity_id) DO UPDATE SET
            created = MAX(created, excluded.created);

        DELETE FROM room_changes WHERE room_id = NEW.room_id AND position <= (
            SELECT position - 10000
            FROM room_change_heads WHERE room_id = NEW.room_id
        );
    END;
CREATE TRIGGER sync_room_insert AFTER INSERT ON rooms  BEGIN INSERT INTO record_room_change (room_id, collection, entity_id) VALUES (NEW.room_id, 'room', NEW.room_id);
INSERT INTO record_room_change (room_id, collection, entity_id) VALUES (NEW.room_id, 'board', NEW.room_id); END;
CREATE TRIGGER sync_room_update AFTER UPDATE OF name, archived_at, expired_through_message_id ON rooms  BEGIN INSERT INTO record_room_change (room_id, collection, entity_id) VALUES (NEW.room_id, 'room', NEW.room_id); END;
CREATE TRIGGER sync_board_update AFTER UPDATE OF version, rules, protocol ON rooms  BEGIN INSERT INTO record_room_change (room_id, collection, entity_id) VALUES (NEW.room_id, 'room', NEW.room_id);
INSERT INTO record_room_change (room_id, collection, entity_id) VALUES (NEW.room_id, 'board', NEW.room_id); END;
CREATE TRIGGER sync_history_policy_update AFTER UPDATE OF history_policy ON rooms WHEN NEW.history_policy IS NOT OLD.history_policy BEGIN INSERT INTO record_room_change (room_id, collection, entity_id) VALUES (NEW.room_id, 'reset', ''); END;
CREATE TRIGGER sync_membership_insert AFTER INSERT ON room_members  BEGIN 
        INSERT INTO room_membership_revisions (room_id, member_id, revision)
        VALUES (NEW.room_id, NEW.member_id, 1)
        ON CONFLICT (room_id, member_id) DO UPDATE SET revision = revision + 1;
        INSERT INTO record_room_change (room_id, collection, entity_id) VALUES (NEW.room_id, 'roster', NEW.member_id);
INSERT INTO record_room_change (room_id, collection, entity_id) VALUES (NEW.room_id, 'room', NEW.room_id);
     END;
CREATE TRIGGER sync_membership_delete AFTER DELETE ON room_members  BEGIN 
        INSERT INTO room_membership_revisions (room_id, member_id, revision)
        VALUES (OLD.room_id, OLD.member_id, 1)
        ON CONFLICT (room_id, member_id) DO UPDATE SET revision = revision + 1;
        INSERT INTO record_room_change (room_id, collection, entity_id) VALUES (OLD.room_id, 'roster', OLD.member_id);
INSERT INTO record_room_change (room_id, collection, entity_id) VALUES (OLD.room_id, 'room', OLD.room_id);
     END;
CREATE TRIGGER sync_membership_update AFTER UPDATE OF acked_board_version, responsibility ON room_members  BEGIN INSERT INTO record_room_change (room_id, collection, entity_id) VALUES (NEW.room_id, 'roster', NEW.member_id); END;
CREATE TRIGGER sync_membership_floor_update AFTER UPDATE OF joined_after ON room_members WHEN NEW.joined_after IS NOT OLD.joined_after BEGIN INSERT INTO record_room_change (room_id, collection, entity_id) VALUES (NEW.room_id, 'reset', ''); END;
CREATE TRIGGER sync_leadership_insert AFTER INSERT ON room_leadership  BEGIN INSERT INTO record_room_change (room_id, collection, entity_id) VALUES (NEW.room_id, 'board', NEW.room_id); END;
CREATE TRIGGER sync_leadership_update AFTER UPDATE OF leader_member_id ON room_leadership WHEN NEW.leader_member_id IS NOT OLD.leader_member_id BEGIN INSERT INTO record_room_change (room_id, collection, entity_id) VALUES (NEW.room_id, 'board', NEW.room_id); END;
CREATE TRIGGER sync_child_insert AFTER INSERT ON child_rooms  BEGIN INSERT INTO record_room_change (room_id, collection, entity_id) VALUES (NEW.room_id, 'room', NEW.room_id); END;
CREATE TRIGGER sync_child_expiry_update AFTER UPDATE OF expires_us ON child_rooms WHEN NEW.expires_us IS NOT OLD.expires_us BEGIN INSERT INTO record_room_change (room_id, collection, entity_id) VALUES (NEW.room_id, 'room', NEW.room_id); END;
CREATE TRIGGER sync_message_insert AFTER INSERT ON messages WHEN NEW.room_id IS NOT NULL BEGIN INSERT INTO record_room_change (room_id, collection, entity_id) VALUES (NEW.room_id, 'messages', CAST(NEW.message_id AS TEXT)); END;
CREATE TRIGGER sync_message_update AFTER UPDATE ON messages WHEN NEW.room_id IS NOT NULL BEGIN INSERT INTO record_room_change (room_id, collection, entity_id) VALUES (NEW.room_id, 'messages', CAST(NEW.message_id AS TEXT)); END;
CREATE TRIGGER sync_message_delete AFTER DELETE ON messages WHEN OLD.room_id IS NOT NULL BEGIN INSERT INTO record_room_change (room_id, collection, entity_id) VALUES (OLD.room_id, 'messages', CAST(OLD.message_id AS TEXT)); END;
CREATE TRIGGER sync_task_insert AFTER INSERT ON tasks  BEGIN 
        INSERT INTO record_room_change (room_id, collection, entity_id, created)
        VALUES (NEW.room_id, 'tasks', NEW.task_id, 1);
         END;
CREATE TRIGGER sync_task_update AFTER UPDATE ON tasks  BEGIN INSERT INTO record_room_change (room_id, collection, entity_id) VALUES (NEW.room_id, 'tasks', NEW.task_id); END;
CREATE TRIGGER sync_task_delete AFTER DELETE ON tasks  BEGIN INSERT INTO record_room_change (room_id, collection, entity_id) VALUES (OLD.room_id, 'reset', ''); END;
CREATE TRIGGER sync_task_addressee_insert AFTER INSERT ON task_addressees  BEGIN 
        INSERT INTO record_room_change (room_id, collection, entity_id)
        SELECT t.room_id, 'reset', '' FROM tasks AS t WHERE t.task_id = NEW.task_id
        AND NOT EXISTS (
            SELECT 1 FROM room_change_transaction AS tx
            JOIN room_change_heads AS head ON head.group_key = tx.group_key AND head.room_id = t.room_id
            JOIN room_changes AS change ON change.room_id = head.room_id AND change.position = head.position
            WHERE change.collection = 'tasks' AND change.entity_id = NEW.task_id AND change.created = 1
        );
         END;
CREATE TRIGGER sync_task_addressee_delete AFTER DELETE ON task_addressees  BEGIN 
        INSERT INTO record_room_change (room_id, collection, entity_id)
        SELECT t.room_id, 'reset', '' FROM tasks AS t WHERE task_id = OLD.task_id;
     END;
CREATE TRIGGER sync_task_addressee_update AFTER UPDATE ON task_addressees  BEGIN 
        INSERT INTO record_room_change (room_id, collection, entity_id)
        SELECT t.room_id, 'reset', '' FROM tasks AS t WHERE task_id = OLD.task_id;
    
        INSERT INTO record_room_change (room_id, collection, entity_id)
        SELECT t.room_id, 'reset', '' FROM tasks AS t WHERE task_id = NEW.task_id;
     END;
DELETE FROM "sqlite_sequence";
INSERT INTO "sqlite_sequence" VALUES('room_activity',19);
INSERT INTO "sqlite_sequence" VALUES('room_log',13);
INSERT INTO "sqlite_sequence" VALUES('task_events',1);
COMMIT;
