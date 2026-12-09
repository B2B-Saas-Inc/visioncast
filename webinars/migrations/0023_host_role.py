from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("webinars", "0022_sponsor_deliverables"),
    ]

    operations = [
        migrations.AddField(
            model_name="host",
            name="role",
            field=models.CharField(
                choices=[("host", "Host"), ("guest", "Guest")],
                default="host",
                help_text="Host: runs the session. Guest: an invited speaker.",
                max_length=16,
            ),
        ),
    ]
