"""bundle/jobs/notebooks/personal_schema.py: a personal, project or team schema on request.

The notebook runs top to bottom, so each test runs it with stand-ins for dbutils and spark
and checks the SQL it sends.
"""
import json
import sys
import types
import unittest

from notebook_helpers import ROOT, RecordsSpark, render_notebook

NOTEBOOK = (ROOT / "bundle/jobs/notebooks/personal_schema.py").read_text()
GROUPS = {"a@contoso.com": ["fin-data-eng", "fin-local"], "sam.lee@contoso.com": []}   # each user's groups
CONFIG = {"prefix": "cd_", "privileges": ["ALL_PRIVILEGES", "MANAGE"], "owner": "fin_platform_admins", "allowed_catalogs": ["fin_citizen_dev"], "temporary_days": 30,
          "temporary_privileges": ["USE_SCHEMA", "SELECT", "MODIFY", "CREATE_TABLE"]}
MODEL = {"comment_model": "system.ai.claude-sonnet-5-5"}   # a run parameter, from the app's Settings



class Exit(Exception):
    """dbutils.notebook.exit: ends the run, successfully."""


class FakeSpark:
    def __init__(self, schemas, raced=(), answer="Holds the sales team's weekly forecasts."):
        self.schemas, self.sql_run, self.asked = schemas, [], []   # schemas: {name: {tag: value}}
        self.raced = set(raced)   # created by another run between this run's check and its CREATE
        self.answer = answer      # what ai_query answers; an Exception: it fails

    def sql(self, text, args=None):
        self.sql_run.append(text)
        if "ai_query" in text:
            self.asked.append(args)
            if isinstance(self.answer, Exception):
                raise self.answer
            return types.SimpleNamespace(first=lambda: types.SimpleNamespace(text=self.answer))
        if text.startswith("CREATE SCHEMA") and any(f".`{s}`" in text for s in self.raced):
            raise RuntimeError("[SCHEMA_ALREADY_EXISTS] Cannot create schema because it already exists.")
        if text.startswith("GRANT") and text.endswith("TO `fin-local`"):   # a workspace-local group
            raise RuntimeError("[PRINCIPAL_DOES_NOT_EXIST] Could not find principal with name fin-local")
        if "information_schema.schemata" in text:
            rows = [1 for s in self.schemas if f"schema_name = '{s}'" in text]
        elif "information_schema.schema_tags" in text and "tag_name IN" in text:   # every schema's tags of these names
            rows = [types.SimpleNamespace(schema_name=s, tag_name=k, tag_value=v) for s, tags in self.schemas.items()
                    for k, v in tags.items() if f"'{k}'" in text]
        elif "information_schema.schema_tags" in text:
            rows = [types.SimpleNamespace(tag_value=v) for s, tags in self.schemas.items() for k, v in tags.items()
                    if f"schema_name = '{s}'" in text and f"tag_name = '{k}'" in text]
        else:
            rows = []
        return types.SimpleNamespace(count=lambda: len(rows), collect=lambda: rows)


def run(params, schemas=None, config=None, records=None, raced=(), answer=None, asked=None, members=None):
    """Run the notebook with these request parameters (catalog defaults to the allowed one);
    returns (SQL statements, the exit value). asked, a list: gets each ai_query's parameters.
    members: {account: [groups through which it reaches the catalog]} for the builder check (an
    account not in it does not exist); an Exception: the check fails."""
    values = {"catalog": "fin_citizen_dev", **params}
    notebook = render_notebook(NOTEBOOK, {**CONFIG, **(config or {})})
    spark = FakeSpark(schemas or {}, raced, **({"answer": answer} if answer is not None else {}))
    spark.asked = asked if asked is not None else spark.asked
    out = {}

    def exit_(value):
        out["value"] = value
        raise Exit

    dbutils = types.SimpleNamespace(
        widgets=types.SimpleNamespace(text=lambda name, default: None, get=lambda name: values.get(name, "")),
        notebook=types.SimpleNamespace(exit=exit_))
    users = types.SimpleNamespace(list=lambda filter, attributes: [
        types.SimpleNamespace(groups=[types.SimpleNamespace(display=g) for g in GROUPS[e]]) for e in GROUPS if f'"{e}"' in filter])
    sdk = types.ModuleType("databricks.sdk")
    def effective(method, path, query=None):
        if isinstance(members, Exception):
            raise members
        if query["principal"] not in (members or {}):
            raise RuntimeError(f"Could not find principal with name {query['principal']}.")
        return {"privilege_assignments": [{"principal": g} for g in members[query["principal"]]]}
    sdk.WorkspaceClient = lambda: types.SimpleNamespace(users=users, api_client=types.SimpleNamespace(do=effective))
    names = ("databricks", "databricks.sdk")
    saved = {k: sys.modules.get(k) for k in names}
    sys.modules.update(dict(zip(names, (types.ModuleType("databricks"), sdk))))
    try:
        reads = RecordsSpark(records or {}, spark.sql)   # the app's records, when the check is on
        exec(compile(notebook, "personal_schema.py", "exec"), {"dbutils": dbutils, "spark": reads, "print": lambda *a: None})
    except Exit:
        pass
    finally:
        for k, v in saved.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v
    changes = [s for s in spark.sql_run if not s.startswith("SELECT")]
    return changes, json.loads(out["value"]) if "value" in out else None


class PersonalSchema(unittest.TestCase):
    def test_creates_tags_grants_and_hands_over_a_new_schema(self):
        sql, result = run({"user": "Sam.Lee@contoso.com", "request_id": "REQ-42"})
        self.assertEqual(result, {"catalog": "fin_citizen_dev", "schema": "cd_sam_lee", "kind": "personal",
                                  "user": "sam.lee@contoso.com", "owner_group": "", "reason": "", "created": True,
                                  "granted": ["sam.lee@contoso.com"]})
        self.assertEqual(sql[0], "CREATE SCHEMA `fin_citizen_dev`.`cd_sam_lee` "
                                 "COMMENT 'Personal schema of sam.lee@contoso.com (citizen development)'")
        self.assertIn("'cd_managed_by' = 'self_service', 'cd_user' = 'sam.lee@contoso.com', 'cd_schema_kind' = 'personal', 'cd_created' = ", sql[1])
        self.assertIn("'cd_request_id' = 'REQ-42'", sql[1])
        self.assertEqual(sql[2], "GRANT ALL PRIVILEGES, MANAGE ON SCHEMA `fin_citizen_dev`.`cd_sam_lee` TO `sam.lee@contoso.com`",
                         "SQL spells ALL_PRIVILEGES as ALL PRIVILEGES; MANAGE lets them share it")
        self.assertEqual(sql[3], "ALTER SCHEMA `fin_citizen_dev`.`cd_sam_lee` OWNER TO `fin_platform_admins`")
        self.assertEqual(len(sql), 4)

    def test_tags_come_before_the_grant_so_a_failed_run_can_be_run_again(self):
        sql, _ = run({"user": "a@contoso.com"})
        self.assertLess(next(i for i, s in enumerate(sql) if "SET TAGS" in s), next(i for i, s in enumerate(sql) if s.startswith("GRANT")))

    def test_running_again_for_the_same_user_keeps_the_created_date(self):
        sql, result = run({"user": "a@contoso.com"}, {"cd_a": {"cd_user": "a@contoso.com", "cd_created": "2026-01-01"}})
        self.assertFalse(result["created"])
        self.assertNotIn("cd_created", sql[1])

    def test_a_temporary_schema_is_the_users_and_tagged_to_expire(self):
        import datetime as dt
        sql, result = run({"user": "a@contoso.com", "schema": "cd_tmp_try_this", "temporary": "true", "reason": "Trying a join."})
        expires = (dt.date.today() + dt.timedelta(days=30)).isoformat()
        self.assertEqual((result["schema"], result["kind"], result["expires"]), ("cd_tmp_try_this", "temporary", expires))
        self.assertEqual(sql[0], f"CREATE SCHEMA `fin_citizen_dev`.`cd_tmp_try_this` COMMENT 'Temporary schema of a@contoso.com, until {expires} (citizen development)'")
        self.assertIn("'cd_schema_kind' = 'temporary'", sql[1])
        self.assertIn(f"'cd_expires' = '{expires}'", sql[1])
        self.assertEqual([s for s in sql if s.startswith("GRANT")], ["GRANT USE SCHEMA, SELECT, MODIFY, CREATE TABLE ON SCHEMA `fin_citizen_dev`.`cd_tmp_try_this` TO `a@contoso.com`"],
                         "the user's alone, to use and never to share: no MANAGE, no ALL PRIVILEGES")
        self.assertEqual(sql[-1], "ALTER SCHEMA `fin_citizen_dev`.`cd_tmp_try_this` OWNER TO `fin_platform_admins`", "owned by catalog_owner, never the user")
        _, result = run({"user": "a@contoso.com", "schema": "cd_tmp_try_this", "temporary": "true"}, config={"temporary_days": 7})
        self.assertEqual(result["expires"], (dt.date.today() + dt.timedelta(days=7)).isoformat(), "app.yaml jobs.temporary_schema.days")

    def test_running_a_temporary_schema_again_keeps_its_date(self):
        mine = {"cd_tmp_x": {"cd_user": "a@contoso.com", "cd_schema_kind": "temporary", "cd_expires": "2099-01-01"}}
        sql, result = run({"user": "a@contoso.com", "schema": "cd_tmp_x", "temporary": "true"}, mine)
        self.assertFalse(result["created"])
        self.assertNotIn("cd_expires", sql[0], "its date stays: a run again never extends it")

    def test_one_temporary_schema_at_a_time_until_it_expires(self):
        import datetime as dt
        today = dt.date.today()
        live = {"cd_tmp_old": {"cd_user": "a@contoso.com", "cd_schema_kind": "temporary", "cd_expires": (today + dt.timedelta(days=3)).isoformat()}}
        with self.assertRaisesRegex(ValueError, f"already have 1 temporary schema, the most you may have: fin_citizen_dev.cd_tmp_old \\(until {(today + dt.timedelta(days=3)).isoformat()}\\)"):
            run({"user": "a@contoso.com", "schema": "cd_tmp_new", "temporary": "true"}, live)
        for others, why in (({"cd_tmp_old": {**live["cd_tmp_old"], "cd_expires": (today - dt.timedelta(days=1)).isoformat()}}, "expired"),
                            ({"cd_tmp_old": {**live["cd_tmp_old"], "cd_user": "sam.lee@contoso.com"}}, "someone else's"),
                            ({"cd_tmp_old": {**live["cd_tmp_old"], "cd_schema_kind": "project"}}, "not a temporary one")):
            with self.subTest(why):
                _, result = run({"user": "a@contoso.com", "schema": "cd_tmp_new", "temporary": "true"}, others)
                self.assertTrue(result["created"])
        _, result = run({"user": "a@contoso.com"}, live)
        self.assertEqual(result["kind"], "personal", "other kinds are not counted")

    def test_more_time_moves_its_expiry_out_by_the_days_asked(self):
        import datetime as dt
        mine = {"cd_tmp_x": {"cd_user": "a@contoso.com", "cd_schema_kind": "temporary", "cd_expires": (dt.date.today() + dt.timedelta(days=2)).isoformat()}}
        sql, result = run({"user": "a@contoso.com", "schema": "cd_tmp_x", "temporary": "true", "action": "extend", "days": "30"}, mine)
        until = (dt.date.today() + dt.timedelta(days=32)).isoformat()
        self.assertEqual(sql, [f"ALTER SCHEMA `fin_citizen_dev`.`cd_tmp_x` SET TAGS ('cd_expires' = '{until}')"], "from its current date; nothing else")
        self.assertEqual((result["action"], result["expires"]), ("extend", until))

    def test_an_extension_asked_for_before_it_was_30_days_still_runs(self):
        import datetime as dt
        mine = {"cd_tmp_x": {"cd_user": "a@contoso.com", "cd_schema_kind": "temporary", "cd_expires": (dt.date.today() + dt.timedelta(days=2)).isoformat()}}
        _, result = run({"user": "a@contoso.com", "schema": "cd_tmp_x", "temporary": "true", "action": "extend", "days": "7"}, mine)
        self.assertEqual(result["expires"], (dt.date.today() + dt.timedelta(days=9)).isoformat(), "a 7-day request waiting at the upgrade, approved after it")

    def test_more_time_is_only_for_a_temporary_schema_of_theirs(self):
        for params, schemas, message in (
                ({"days": "30", "action": "extend"}, {}, "not a temporary schema of"),
                ({"days": "30", "action": "extend"}, {"cd_tmp_x": {"cd_user": "bo@contoso.com", "cd_schema_kind": "temporary"}}, "not a@contoso.com's"),
                ({"action": "extend", "days": "30"}, {"cd_tmp_x": {"cd_user": "a@contoso.com", "cd_schema_kind": "project"}}, "already a project schema"),
                ({"days": "14", "action": "extend"}, {}, "days is 30"),
                ({"action": "convert"}, {}, "action is extend, hold, release, purge, restore or empty"),   # keeping it: not offered for now
                ({"action": "hold"}, {}, "names the request it is for")):
            with self.subTest(params=params), self.assertRaisesRegex(ValueError, message):
                run({"user": "a@contoso.com", "schema": "cd_tmp_x", "temporary": "true", **params}, schemas)
        with self.assertRaisesRegex(ValueError, "is for a temporary schema"):
            run({"user": "a@contoso.com", "schema": "sales", "action": "extend", "days": "30"})

    def test_an_old_personal_schema_made_temporary_gets_more_time_by_its_name(self):
        mine = {"cd_a": {"cd_user": "a@contoso.com", "cd_schema_kind": "temporary", "cd_expires": "2099-01-01", "cd_converted_from": "personal"}}
        sql, _ = run({"user": "a@contoso.com", "schema": "cd_a", "temporary": "true", "action": "extend", "days": "30"}, mine)
        self.assertTrue(sql[0].startswith("ALTER SCHEMA `fin_citizen_dev`.`cd_a` SET TAGS ('cd_expires' = '2099-01-31')"))

    def test_a_temporary_schema_can_never_be_given_sharing_rights(self):
        for rights in (["SELECT", "MANAGE"], ["ALL_PRIVILEGES"]):
            with self.subTest(rights=rights), self.assertRaisesRegex(ValueError, "never shared"):
                run({"user": "a@contoso.com", "schema": "cd_tmp_x", "temporary": "true"}, config={"temporary_privileges": rights})
        sql, _ = run({"user": "a@contoso.com", "schema": "sales_forecast", "reason": "Forecasts."})
        self.assertIn("GRANT ALL PRIVILEGES, MANAGE ON SCHEMA `fin_citizen_dev`.`sales_forecast`", " ".join(sql), "other kinds keep theirs")

    def test_a_temporary_schema_is_named_and_alone(self):
        for params, message in (({"schema": "try_this"}, "named cd_tmp_<name>"),
                                ({"schema": "cd_tmp_x", "owner_group": "fin-data-eng"}, "the user's alone")):
            with self.subTest(params=params), self.assertRaisesRegex(ValueError, message):
                run({"user": "a@contoso.com", "temporary": "true", **params})

    def test_a_run_again_never_changes_a_schemas_kind(self):
        with self.assertRaisesRegex(ValueError, "already a personal schema, not a temporary one"):
            run({"user": "tmp_x@contoso.com", "schema": "cd_tmp_x", "temporary": "true"},
                {"cd_tmp_x": {"cd_user": "tmp_x@contoso.com", "cd_schema_kind": "personal"}})

    def test_an_existing_schema_that_is_not_the_users_is_refused(self):
        for schemas in ({"cd_a": {"cd_user": "someone.else@contoso.com"}},   # another person's
                        {"cd_a": {}}):                                         # untagged, made another way
            with self.subTest(schemas=schemas), self.assertRaises(ValueError):
                run({"user": "a@contoso.com"}, schemas)
        with self.assertRaises(ValueError):
            run({"user": "a@contoso.com", "schema": "shared"}, {"shared": {}})  # asking for a shared schema

    def test_two_requests_for_one_new_name_never_share_it(self):
        # Both runs saw the name free; the other run created it first: this one stops, changing nothing.
        with self.assertRaisesRegex(ValueError, "just created by another request: choose another name"):
            run({"user": "a@contoso.com", "schema": "fin_forecast"}, raced={"fin_forecast"})
        sql, _ = run({"user": "a@contoso.com", "schema": "fin_forecast"}, {"fin_forecast": {"cd_user": "a@contoso.com"}})
        self.assertFalse(any(q.startswith("CREATE") for q in sql), "the user's own, run again: not created again")
        self.assertTrue(any(q.startswith("GRANT") for q in sql), "and still granted")

    def test_schema_and_catalog_can_be_given(self):
        sql, result = run({"user": "a@contoso.com", "schema": "team_sandbox", "catalog": "fin_citizen_dev"})
        self.assertEqual(result["schema"], "team_sandbox")
        self.assertTrue(sql[0].startswith("CREATE SCHEMA `fin_citizen_dev`.`team_sandbox`"))

    def test_a_project_schema_is_tagged_as_one(self):
        sql, result = run({"user": "a@contoso.com", "schema": "sales_bookings"})
        self.assertEqual((result["schema"], result["kind"]), ("sales_bookings", "project"))
        self.assertIn("'cd_schema_kind' = 'project'", sql[1])
        self.assertEqual([s for s in sql if s.startswith("GRANT")], ["GRANT ALL PRIVILEGES, MANAGE ON SCHEMA `fin_citizen_dev`.`sales_bookings` TO `a@contoso.com`"])
        _, result = run({"user": "a@contoso.com"})
        self.assertEqual(result["kind"], "personal")

    def test_the_reason_is_kept_with_the_run_and_never_sql_text(self):
        reason = "Forecast the pipeline'; DROP SCHEMA x; --"
        sql, result = run({"user": "a@contoso.com", "schema": "sales_forecast", "reason": reason})
        self.assertEqual(result["reason"], reason)
        self.assertFalse(any("DROP" in s for s in sql))
        asked = []
        sql, _ = run({"user": "a@contoso.com", "schema": "sales_forecast", "reason": reason, **MODEL}, asked=asked, answer="Forecasts.")
        self.assertFalse(any(reason in s for s in sql), "with a model, only ai_query's parameter")
        self.assertIn(reason, asked[0]["prompt"])
        with self.assertRaisesRegex(ValueError, "at most 1000 characters"):
            run({"user": "a@contoso.com", "schema": "sales_forecast", "reason": "x" * 1001})

    def test_a_new_project_or_team_schema_says_what_it_is_for(self):
        asked = []
        sql, result = run({"user": "a@contoso.com", "schema": "sales_forecast", "reason": "Weekly forecasts for the sales team.", **MODEL},
                          asked=asked)
        self.assertTrue(result["created"])
        self.assertEqual(sql[-2:], ["COMMENT ON SCHEMA `fin_citizen_dev`.`sales_forecast` IS 'Holds the sales team\\'s weekly forecasts.'",
                                    "ALTER SCHEMA `fin_citizen_dev`.`sales_forecast` OWNER TO `fin_platform_admins`"],
                         "written before the hand-over, while the job still owns it")
        self.assertEqual(asked[0]["model"], "system.ai.claude-sonnet-5-5")
        self.assertIn("project schema named sales_forecast", asked[0]["prompt"])
        self.assertTrue(asked[0]["prompt"].endswith("Weekly forecasts for the sales team."), "the reason, as a parameter")
        self.assertTrue(sql[0].endswith("COMMENT 'Project schema of a@contoso.com (citizen development)'"), "the plain comment first")
        sql, _ = run({"user": "a@contoso.com", "schema": "fin_reporting", "owner_group": "fin-data-eng", "reason": "Reports.", **MODEL})
        self.assertTrue(any(s.startswith("COMMENT ON SCHEMA `fin_citizen_dev`.`fin_reporting`") for s in sql), "a team schema too")

    def test_a_model_name_that_is_not_one_is_refused_before_any_change(self):
        with self.assertRaisesRegex(ValueError, "comment_model must be a model's name"):
            run({"user": "a@contoso.com", "schema": "sales_forecast", "reason": "Forecasts.", "comment_model": "x', 'y"})

    def test_the_models_text_is_one_escaped_line_never_sql(self):
        sql, _ = run({"user": "a@contoso.com", "schema": "sales_forecast", "reason": "Forecasts.", **MODEL},
                     answer="\"Forecasts\\ for\n sales'; DROP SCHEMA x; --\"" + "x" * 600)
        comment = next(s for s in sql if s.startswith("COMMENT ON"))
        self.assertTrue(comment.startswith("COMMENT ON SCHEMA `fin_citizen_dev`.`sales_forecast` IS 'Forecasts\\\\ for sales\\'; DROP SCHEMA x; --"))
        self.assertNotIn("\n", comment)
        self.assertLess(len(comment), 600, "at most 500 characters of it")

    def test_without_an_answer_the_schema_keeps_its_plain_comment(self):
        sql, result = run({"user": "a@contoso.com", "schema": "sales_forecast", "reason": "Forecasts.", **MODEL},
                          answer=RuntimeError("PERMISSION_DENIED: no EXECUTE on the model"))
        self.assertTrue(result["created"], "never a reason to fail the request")
        self.assertFalse([s for s in sql if s.startswith("COMMENT ON")])
        sql, _ = run({"user": "a@contoso.com", "schema": "sales_forecast", "reason": "Forecasts.", **MODEL}, answer="  ")
        self.assertFalse([s for s in sql if s.startswith("COMMENT ON")], "an empty answer: no comment")

    def test_only_a_new_project_or_team_schema_with_a_reason_and_a_model_is_described(self):
        for params, schemas, why in (
                ({"user": "sam.lee@contoso.com", "reason": "Mine.", **MODEL}, None, "a personal schema"),
                ({"user": "a@contoso.com", "schema": "sales_forecast", **MODEL}, None, "no reason"),
                ({"user": "a@contoso.com", "schema": "sales_forecast", "reason": "Forecasts."}, None, "no model: Settings turned it off"),
                ({"user": "a@contoso.com", "schema": "sales_forecast", "reason": "Forecasts.", **MODEL},
                 {"sales_forecast": {"cd_user": "a@contoso.com"}}, "run again: it has its comment")):
            with self.subTest(why):
                asked = []
                sql, result = run(params, schemas=schemas, asked=asked)
                self.assertIsNotNone(result)
                self.assertEqual(asked, [])
                self.assertFalse([s for s in sql if s.startswith("COMMENT ON")])

    def test_a_team_schema_is_granted_to_the_user_and_their_group(self):
        sql, result = run({"user": "a@contoso.com", "schema": "fin_reporting", "owner_group": "fin-data-eng"})
        self.assertEqual((result["kind"], result["owner_group"]), ("team", "fin-data-eng"))
        self.assertIn("'cd_schema_kind' = 'team'", sql[1])
        self.assertEqual(sql[-2], "ALTER SCHEMA `fin_citizen_dev`.`fin_reporting` SET TAGS ('cd_owner_group' = 'fin-data-eng')",
                         "the group is recorded once it has the schema")
        self.assertIn("COMMENT 'Team schema of fin-data-eng (citizen development)'", sql[0])
        self.assertEqual([s for s in sql if s.startswith("GRANT")], [
            "GRANT ALL PRIVILEGES, MANAGE ON SCHEMA `fin_citizen_dev`.`fin_reporting` TO `a@contoso.com`",
            "GRANT ALL PRIVILEGES, MANAGE ON SCHEMA `fin_citizen_dev`.`fin_reporting` TO `fin-data-eng`"])

    def test_a_team_schema_takes_any_account_group(self):
        # Membership is not checked (the job runs in the hub, which does not see a person's groups).
        sql, result = run({"user": "a@contoso.com", "schema": "fin_reporting", "owner_group": "fin-finance"})
        self.assertEqual(result["owner_group"], "fin-finance", "a group they are not in")
        self.assertTrue(any(q.startswith("GRANT") and q.endswith("TO `fin-finance`") for q in sql))
        with self.assertRaisesRegex(ValueError, "personal schema is the user's alone"):
            run({"user": "a@contoso.com", "owner_group": "fin-data-eng"})
        with self.assertRaisesRegex(ValueError, "fin-local cannot be given the schema: Unity Catalog grants only to account groups"):
            run({"user": "a@contoso.com", "schema": "fin_reporting", "owner_group": "fin-local"})
        with self.assertRaisesRegex(ValueError, "not a group name"):   # before it goes anywhere near SQL
            run({"user": "a@contoso.com", "schema": "fin_reporting", "owner_group": "x` TO `users"})

    def test_a_project_schema_cannot_take_a_personal_name(self):
        with self.assertRaisesRegex(ValueError, "may not start with cd_"):
            run({"user": "a@contoso.com", "schema": "cd_bo"})
        _, result = run({"user": "a@contoso.com", "schema": "cd_a"})   # asking for your own personal one by name is fine
        self.assertEqual(result["kind"], "personal")

    def test_no_owner_leaves_the_owner_alone(self):
        sql, _ = run({"user": "a@contoso.com"}, config={"owner": ""})
        self.assertFalse(any("OWNER TO" in s for s in sql))

    def test_bad_requests_are_refused_before_any_change(self):
        for params in ({"user": ""}, {"user": "not-an-email"}, {"user": "a`@contoso.com"},
                       {"user": "a@contoso.com", "schema": "Bad-Name"}, {"user": "a@contoso.com", "schema": "x`; DROP"},
                       {"user": "a@contoso.com", "catalog": "other_catalog"},
                       {"user": "a@contoso.com", "catalog": ""},              # the catalog is required
                       {"user": "a@contoso.com", "request_id": "x'; DROP"}):
            with self.subTest(params=params), self.assertRaises(ValueError):
                run(params)
        with self.assertRaises(ValueError):
            run({"user": "a@contoso.com"}, config={"privileges": ["ALL PRIVILEGES; DROP"]})

    def test_a_run_cannot_change_the_settings_written_in(self):
        # Databricks hands a run's parameters to the notebook even when the job does not
        # define them; the settings are written into the notebook, not read from widgets.
        sql, _ = run({"user": "a@contoso.com", "owner": "users", "privileges": "MANAGE", "prefix": "x_",
                      "allowed_catalogs": "other"})
        self.assertIn("OWNER TO `fin_platform_admins`", sql[-1])
        self.assertTrue(sql[0].startswith("CREATE SCHEMA `fin_citizen_dev`.`cd_a`"))
        self.assertIn("GRANT ALL PRIVILEGES, MANAGE ON", sql[2])



ON = {"requests_catalog": "cd_requests", "workspace_name": "fin", "human_approval": ["project_schema", "team_schema"]}
TEAM = {"user": "a@contoso.com", "schema": "fin_reporting", "owner_group": "fin-data-eng", "request_id": "ss-1"}
TEAM_RECORD = {"kind": "team_schema", "workspace": "fin", "requested_by": "a@contoso.com", "name": "fin_reporting", "owner_group": "fin-data-eng"}
MINE = {"kind": "personal_schema", "workspace": "fin", "requested_by": "a@contoso.com", "name": "cd_a", "owner_group": ""}


PAIRED = {"privileged_account_prefix": "azure-", "builder_groups": ["fin-builders", "fin-publishers"]}
BUILDER = {"azure-a@contoso.com": ["fin-builders"], "a@contoso.com": ["fin-explorers"]}
READ = "USE SCHEMA, SELECT, READ VOLUME, EXECUTE"


class PairedAccounts(unittest.TestCase):
    """A person's two accounts (privileged_account_prefix): a new schema goes to both, read and write
    for the privileged one (a builder or publisher there), read only for the regular one; either
    account may ask, extend, delete or restore."""

    def test_from_either_account_both_get_it(self):
        for asker in ("a@contoso.com", "azure-a@contoso.com", "Azure-A@contoso.com"):
            with self.subTest(asker=asker):
                sql, result = run({"user": asker, "schema": "cd_tmp_x", "temporary": "true"}, config=PAIRED, members=BUILDER)
                grants = [s for s in sql if s.startswith("GRANT")]
                self.assertEqual(grants, ["GRANT USE SCHEMA, SELECT, MODIFY, CREATE TABLE ON SCHEMA `fin_citizen_dev`.`cd_tmp_x` TO `azure-a@contoso.com`",
                                          f"GRANT {READ} ON SCHEMA `fin_citizen_dev`.`cd_tmp_x` TO `a@contoso.com`"])
                self.assertEqual(result["granted"], ["a@contoso.com", "azure-a@contoso.com"])

    def test_a_permanent_schema_gives_the_privileged_account_all_and_the_regular_one_read(self):
        sql, _ = run({"user": "a@contoso.com", "schema": "sales", "reason": "Monthly sales reporting."}, config=PAIRED, members=BUILDER)
        grants = [s for s in sql if s.startswith("GRANT")]
        self.assertEqual(grants[0], "GRANT ALL PRIVILEGES, MANAGE ON SCHEMA `fin_citizen_dev`.`sales` TO `azure-a@contoso.com`")
        self.assertEqual(grants[1], f"GRANT {READ} ON SCHEMA `fin_citizen_dev`.`sales` TO `a@contoso.com`")

    def test_the_privileged_account_must_be_a_builder_or_publisher_there(self):
        with self.assertRaisesRegex(ValueError, "Your Azure PIM account azure-a@contoso.com is not in the Builder role"):
            run({"user": "a@contoso.com", "schema": "cd_tmp_x", "temporary": "true"}, config=PAIRED,
                members={"a@contoso.com": ["fin-explorers"], "azure-a@contoso.com": ["fin-explorers"]})   # an explorer only
        with self.assertRaisesRegex(ValueError, "Your Azure PIM account azure-a@contoso.com was not found"):
            run({"user": "a@contoso.com", "schema": "cd_tmp_x", "temporary": "true"}, config=PAIRED,
                members={"a@contoso.com": ["fin-explorers"]})   # no PIM account at all
        _, result = run({"user": "a@contoso.com", "schema": "cd_tmp_x", "temporary": "true"}, config=PAIRED,
                        members={"azure-a@contoso.com": ["fin-publishers"], "a@contoso.com": []})
        self.assertTrue(result["created"], "a publisher counts too")
        with self.assertRaisesRegex(ValueError, "can't be checked just now"):
            run({"user": "a@contoso.com", "schema": "cd_tmp_x", "temporary": "true"}, config=PAIRED, members=PermissionError("denied"))

    def test_a_missing_regular_account_is_skipped(self):
        sql, _ = run({"user": "azure-b@contoso.com", "schema": "cd_tmp_x", "temporary": "true"}, config=PAIRED,
                     members={"azure-b@contoso.com": ["fin-builders"]})
        self.assertTrue(any(s.endswith("TO `azure-b@contoso.com`") for s in sql))

    def test_without_the_workspaces_groups_it_stops(self):
        with self.assertRaisesRegex(ValueError, "builder and publisher groups are not known"):
            run({"user": "a@contoso.com", "schema": "cd_tmp_x", "temporary": "true"}, config={**PAIRED, "builder_groups": []}, members=BUILDER)

    def test_a_regular_account_reads_only(self):
        with self.assertRaisesRegex(ValueError, "reads only"):
            run({"user": "a@contoso.com", "schema": "cd_tmp_x", "temporary": "true"},
                config={**PAIRED, "regular_privileges": ["SELECT", "MODIFY"]}, members=BUILDER)

    def test_either_account_owns_it(self):
        mine = {"cd_tmp_x": {"cd_user": "azure-a@contoso.com", "cd_schema_kind": "temporary", "cd_expires": "2099-01-01"}}
        _, result = run({"user": "a@contoso.com", "schema": "cd_tmp_x", "temporary": "true", "action": "extend", "days": "30"}, mine, config=PAIRED)
        self.assertEqual(result["action"], "extend", "made with the PIM account, extended from the regular one")
        with self.assertRaisesRegex(ValueError, "not b@contoso.com's"):
            run({"user": "b@contoso.com", "schema": "cd_tmp_x", "temporary": "true", "action": "extend", "days": "30"}, mine, config=PAIRED)
        with self.assertRaisesRegex(ValueError, "You already have 1 temporary schema"):
            run({"user": "a@contoso.com", "schema": "cd_tmp_y", "temporary": "true"}, mine, config=PAIRED, members=BUILDER)


class DeleteAndRestore(unittest.TestCase):
    """Deleting a temporary schema now (purge), or giving it its grants back (restore): its owner's,
    or an approver's for them (by)."""
    MINE = {"cd_tmp_x": {"cd_user": "a@contoso.com", "cd_schema_kind": "temporary", "cd_expires": "2099-01-01"}}

    def test_purge_drops_it_with_everything_in_it(self):
        sql, result = run({"user": "a@contoso.com", "schema": "cd_tmp_x", "temporary": "true", "action": "purge"}, self.MINE)
        self.assertEqual(sql, ["DROP SCHEMA `fin_citizen_dev`.`cd_tmp_x` CASCADE"])
        self.assertTrue(result["deleted"])
        _, result = run({"user": "a@contoso.com", "by": "admin@contoso.com", "schema": "cd_tmp_x", "temporary": "true", "action": "purge"}, self.MINE)
        self.assertEqual(result["by"], "admin@contoso.com", "an approver, for its owner")

    def test_only_its_owner_and_only_a_temporary_one(self):
        with self.assertRaisesRegex(ValueError, "not b@contoso.com's"):
            run({"user": "b@contoso.com", "schema": "cd_tmp_x", "temporary": "true", "action": "purge"}, self.MINE)
        with self.assertRaisesRegex(ValueError, "is for a temporary schema"):
            run({"user": "a@contoso.com", "schema": "sales", "action": "purge"})
        with self.assertRaisesRegex(ValueError, "not a temporary schema of"):
            run({"user": "a@contoso.com", "schema": "cd_tmp_gone", "temporary": "true", "action": "purge"}, self.MINE)
        with self.assertRaisesRegex(ValueError, "by must be an email"):
            run({"user": "a@contoso.com", "by": "x; DROP", "schema": "cd_tmp_x", "temporary": "true", "action": "purge"}, self.MINE)

    def test_restore_grants_what_it_got_when_made(self):
        sql, result = run({"user": "a@contoso.com", "schema": "cd_tmp_x", "temporary": "true", "action": "restore"}, self.MINE, config=PAIRED, members=BUILDER)
        self.assertEqual(sql, ["GRANT USE SCHEMA, SELECT, MODIFY, CREATE TABLE ON SCHEMA `fin_citizen_dev`.`cd_tmp_x` TO `azure-a@contoso.com`",
                               f"GRANT {READ} ON SCHEMA `fin_citizen_dev`.`cd_tmp_x` TO `a@contoso.com`"])
        sql, _ = run({"user": "a@contoso.com", "schema": "cd_tmp_x", "temporary": "true", "action": "restore"}, self.MINE)
        self.assertEqual(sql, ["GRANT USE SCHEMA, SELECT, MODIFY, CREATE TABLE ON SCHEMA `fin_citizen_dev`.`cd_tmp_x` TO `a@contoso.com`"], "one account")

    def test_restore_gives_read_and_write_only_to_a_builders_pim_account(self):
        for members, message in (({"a@contoso.com": []}, "was not found"),
                                 ({"a@contoso.com": [], "azure-a@contoso.com": ["fin-explorers"]}, "not in the Builder role")):
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                run({"user": "a@contoso.com", "schema": "cd_tmp_x", "temporary": "true", "action": "restore"}, self.MINE,
                    config=PAIRED, members=members)


class RequestRecord(unittest.TestCase):
    """jobs.require_request_record: only a request the app recorded, as recorded, and approved by
    a person when its kind needs one (app.yaml human_approval)."""

    def test_off_by_default_nothing_is_read(self):
        _, result = run({"user": "a@contoso.com"})
        self.assertEqual(result["schema"], "cd_a")

    def test_a_team_schema_runs_once_an_approver_approved_it(self):
        _, result = run(TEAM, config=ON, records={"ss-1": (TEAM_RECORD, [("reviewed", None), ("approved", None)])})
        self.assertEqual(result["schema"], "fin_reporting")

    def test_a_personal_schema_needs_only_its_record(self):
        _, result = run({"user": "a@contoso.com", "request_id": "ss-2"}, config=ON, records={"ss-2": (MINE, [])})
        self.assertEqual(result["kind"], "personal")

    def test_a_kind_left_out_of_human_approval_needs_only_its_record(self):
        _, result = run(TEAM, config={**ON, "human_approval": ["project_schema"]}, records={"ss-1": (TEAM_RECORD, [])})
        self.assertEqual(result["kind"], "team")

    def test_anything_else_is_refused(self):
        approved = [("approved", None)]
        cases = [
            ("is not a request the Citizen Development app recorded", {**TEAM, "request_id": "ss-404"}, {}),
            ("request_id is required", {**TEAM, "request_id": ""}, {}),
            ("requested_by differ", {"user": "bo@contoso.com", "request_id": "ss-2"}, {"ss-2": ({**MINE, "name": "cd_bo"}, [])}),
            ("name differ", {**TEAM, "schema": "fin_other"}, {"ss-1": (TEAM_RECORD, approved)}),
            ("workspace differ", TEAM, {"ss-1": ({**TEAM_RECORD, "workspace": "sales"}, approved)}),
            ("always needs a person", TEAM, {"ss-1": (TEAM_RECORD, [("reviewed", None)])}),              # waiting
            ("always needs a person", TEAM, {"ss-1": (TEAM_RECORD, [("rejected", None)])}),              # rejected
        ]
        for message, params, records in cases:
            with self.subTest(message=message, records=records), self.assertRaisesRegex(ValueError, message):
                run(params, config=ON, records=records)

if __name__ == "__main__":
    unittest.main()
