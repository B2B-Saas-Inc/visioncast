from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("webinars", "0027_luma_studio")]
    operations = [
        # Historical reports are safe only for sessions that never advanced beyond generation one.
        migrations.AddField("attendanceimport", "admission_generation", models.PositiveIntegerField(default=1)),
        migrations.AddField("occurrence", "recording_source", models.CharField(max_length=600, blank=True)),
    ]
