from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("speakers", "0026_proposal_agreement"),
    ]

    operations = [
        migrations.AddField(
            model_name="sessionpresenter",
            name="left_off_on_resend",
            field=models.BooleanField(db_default=False, default=False, editable=False),
        ),
        migrations.AddField(
            model_name="proposal",
            name="withdrawal_note",
            field=models.TextField(
                blank=True, db_default="", default="", editable=False
            ),
        ),
        migrations.AddField(
            model_name="proposal",
            name="withdrawn_by_team",
            field=models.BooleanField(db_default=False, default=False, editable=False),
        ),
    ]
