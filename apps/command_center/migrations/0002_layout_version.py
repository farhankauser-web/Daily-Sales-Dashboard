from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('command_center', '0001_initial')]
    operations = [
        migrations.AddField(model_name='userdashboardlayout', name='version',
                            field=models.PositiveSmallIntegerField(default=1)),
    ]
