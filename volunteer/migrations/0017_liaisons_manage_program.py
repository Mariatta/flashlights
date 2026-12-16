# The Speaker liaisons set gained "Manage the program" and "See every session
# and presenter". A team's set is copied from the preset when the team is
# made, so teams that already exist are brought along here: every team whose
# member set is still exactly what the preset used to give. A team an admin
# has since edited is left as they made it. Labels are written literally
# rather than imported from volunteer.permission_presets: a data migration
# is a historical record and must stay replayable when that module moves on.

from django.db import migrations

OLD_SET = {
    ("speakers", "liaise_presenters"),
    ("speakers", "assign_checklistitem"),
}
ADDED = {
    ("speakers", "manage_program"),
    ("speakers", "view_program"),
}


def grant_program_to_liaison_teams(apps, schema_editor):
    Team = apps.get_model("volunteer", "Team")
    Permission = apps.get_model("auth", "Permission")
    added = [
        permission
        for permission in Permission.objects.filter(
            content_type__app_label="speakers",
            codename__in=[codename for _, codename in ADDED],
        )
    ]
    if len(added) != len(ADDED):
        # A fresh database: the permission rows are created after the last
        # migration, and there is no team yet to bring along.
        return
    teams = Team.objects.filter(
        permissions__content_type__app_label="speakers",
        permissions__codename="liaise_presenters",
    ).distinct()
    for team in teams:
        held = set(team.permissions.values_list("content_type__app_label", "codename"))
        if held == OLD_SET:
            team.permissions.add(*added)


class Migration(migrations.Migration):

    dependencies = [
        ("auth", "0012_alter_user_first_name_max_length"),
        ("contenttypes", "0002_remove_content_type_name"),
        ("speakers", "0028_co_presenter_invitations"),
        ("volunteer", "0016_flashlights_rebrand"),
    ]

    operations = [
        migrations.RunPython(grant_program_to_liaison_teams, migrations.RunPython.noop),
    ]
