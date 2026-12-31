from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.state import StateApps


def remember_wake_ups(apps: StateApps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    Goal = apps.get_model("django_goals", "Goal")
    Goal.objects.filter(preconditions_mode="any", waiting_for_count__lte=0).update(woken_up=True)


def recount(apps: StateApps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    Goal = apps.get_model("django_goals", "Goal")
    not_achieved, failed = models.F("waiting_for_not_achieved_count"), models.F("waiting_for_failed_count")
    Goal.objects.filter(precondition_failure_behavior="block").update(waiting_for_count=not_achieved)
    Goal.objects.filter(precondition_failure_behavior="proceed").update(waiting_for_count=not_achieved - failed)
    any_mode = Goal.objects.filter(preconditions_mode="any")
    any_mode.filter(waiting_for_count__gt=1).update(waiting_for_count=1)
    any_mode.filter(woken_up=True).update(waiting_for_count=0)


class Migration(migrations.Migration):

    dependencies = [
        ("django_goals", "0013_three_phases"),
    ]

    operations = [
        migrations.RemoveConstraint(
            model_name="goal",
            name="goals_waiting_for_count_any",
        ),
        migrations.RemoveIndex(
            model_name="goal",
            name="goals_unblocking_idx",
        ),
        migrations.RemoveIndex(
            model_name="goal",
            name="goals_waiting_for_precond_idx",
        ),
        migrations.RemoveIndex(
            model_name="goal",
            name="goals_waiting_for_failed_idx",
        ),
        migrations.AddField(
            model_name="goal",
            name="woken_up",
            field=models.BooleanField(
                default=False,
                help_text="Whether something happened that the handler has not seen yet. Matters only in ANY mode.",
            ),
        ),
        migrations.RunPython(remember_wake_ups, recount),
        migrations.AddIndex(
            model_name="goal",
            index=models.Index(
                condition=models.Q(
                    ("state", "waiting_for_preconditions"),
                    models.Q(
                        ("waiting_for_not_achieved_count__lte", 0),
                        models.Q(
                            ("precondition_failure_behavior", "proceed"),
                            (
                                "waiting_for_not_achieved_count__lte",
                                models.F("waiting_for_failed_count"),
                            ),
                        ),
                        models.Q(("preconditions_mode", "any"), ("woken_up", True)),
                        _connector="OR",
                    ),
                ),
                fields=["id"],
                name="goals_ready_idx",
            ),
        ),
        migrations.AddIndex(
            model_name="goal",
            index=models.Index(
                condition=models.Q(
                    ("state", "waiting_for_preconditions"),
                    models.Q(
                        ("waiting_for_not_achieved_count__lte", 0),
                        models.Q(
                            ("precondition_failure_behavior", "proceed"),
                            (
                                "waiting_for_not_achieved_count__lte",
                                models.F("waiting_for_failed_count"),
                            ),
                        ),
                        models.Q(("preconditions_mode", "any"), ("woken_up", True)),
                        _connector="OR",
                        _negated=True,
                    ),
                    ("precondition_failure_behavior", "block"),
                    ("waiting_for_failed_count__gt", 0),
                    models.Q(
                        ("preconditions_mode", "all"),
                        (
                            "waiting_for_failed_count__gte",
                            models.F("waiting_for_not_achieved_count"),
                        ),
                        _connector="OR",
                    ),
                ),
                fields=["id"],
                name="goals_hopeless_idx",
            ),
        ),
        migrations.AddIndex(
            model_name="goal",
            index=models.Index(
                condition=models.Q(
                    ("state", "not_going_to_happen_soon"),
                    models.Q(
                        models.Q(
                            ("waiting_for_not_achieved_count__lte", 0),
                            models.Q(
                                ("precondition_failure_behavior", "proceed"),
                                (
                                    "waiting_for_not_achieved_count__lte",
                                    models.F("waiting_for_failed_count"),
                                ),
                            ),
                            models.Q(("preconditions_mode", "any"), ("woken_up", True)),
                            _connector="OR",
                            _negated=True,
                        ),
                        ("precondition_failure_behavior", "block"),
                        ("waiting_for_failed_count__gt", 0),
                        models.Q(
                            ("preconditions_mode", "all"),
                            (
                                "waiting_for_failed_count__gte",
                                models.F("waiting_for_not_achieved_count"),
                            ),
                            _connector="OR",
                        ),
                        _negated=True,
                    ),
                ),
                fields=["id"],
                name="goals_hopeful_again_idx",
            ),
        ),
        migrations.RemoveField(
            model_name="goal",
            name="waiting_for_count",
        ),
    ]
