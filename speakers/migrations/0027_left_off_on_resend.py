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
    ]
