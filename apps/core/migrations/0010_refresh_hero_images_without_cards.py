import os
import shutil
from django.conf import settings
from django.db import migrations


def refresh_hero_images(apps, schema_editor):
    """
    Replaces seeded desktop and mobile hero artwork in MEDIA_ROOT with the updated
    versions (floating profile/hospital cards removed) from static/images/.
    """
    HomePageSetting = apps.get_model('core', 'HomePageSetting')

    base_dir = str(settings.BASE_DIR)
    media_root = str(settings.MEDIA_ROOT)
    static_images_dir = os.path.join(base_dir, 'static', 'images')
    homepage_media_dir = os.path.join(media_root, 'homepage')
    os.makedirs(homepage_media_dir, exist_ok=True)

    desktop_src = os.path.join(static_images_dir, 'hero_master_1024.png')
    mobile_src = os.path.join(static_images_dir, 'hero_founder_mobile_blended.png')

    if os.path.exists(desktop_src):
        shutil.copy2(desktop_src, os.path.join(homepage_media_dir, 'hero_master_1024.png'))
    if os.path.exists(mobile_src):
        shutil.copy2(mobile_src, os.path.join(homepage_media_dir, 'hero_founder_mobile_blended.png'))

    hp = HomePageSetting.objects.first()
    if hp:
        if hp.hero_background_image and 'hero_master' in str(hp.hero_background_image) and os.path.exists(desktop_src):
            dest = os.path.join(media_root, str(hp.hero_background_image))
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            shutil.copy2(desktop_src, dest)
        if hp.hero_mobile_image and ('hero_founder_mobile' in str(hp.hero_mobile_image) or 'hero_nurse_mobile' in str(hp.hero_mobile_image)) and os.path.exists(mobile_src):
            dest = os.path.join(media_root, str(hp.hero_mobile_image))
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            shutil.copy2(mobile_src, dest)


def reverse_noop(apps, schema_editor):
    pass


class Migration(migrations.Migration):

    dependencies = [
        ('core', '0009_seed_partners_testimonials_and_homepage_assets'),
    ]

    operations = [
        migrations.RunPython(refresh_hero_images, reverse_noop),
    ]
