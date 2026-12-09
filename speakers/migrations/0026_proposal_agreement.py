from django.db import migrations, models


def mark_earlier_general_acceptances(apps, schema_editor):
    """Accepting an invitation to the conference in general used to make
    the person a speaker. Keep those who accepted under that rule."""
    Invitation = apps.get_model("speakers", "Invitation")
    Invitation.objects.filter(session__isnull=True, accepted_at__isnull=False).update(
        made_speaker=True
    )


class Migration(migrations.Migration):

    dependencies = [
        ("speakers", "0025_presenter_withdrew"),
    ]

    operations = [
        migrations.AddField(
            model_name="sessionpresenter",
            name="agreed_at",
            field=models.DateTimeField(blank=True, editable=False, null=True),
        ),
        migrations.AddField(
            model_name="invitation",
            name="made_speaker",
            field=models.BooleanField(db_default=False, default=False, editable=False),
        ),
        migrations.RunPython(
            mark_earlier_general_acceptances, migrations.RunPython.noop
        ),
    ]
