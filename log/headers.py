"""Reusable course artwork. Only fixed asset paths and normalized PNGs are served."""
from io import BytesIO
from PIL import Image, ImageOps
from django.db import IntegrityError, transaction
from django.http import JsonResponse, HttpResponse
from django.shortcuts import get_object_or_404
from .models import SoftwareLogo

LOGOS = {"chatgpt":"ChatGPT", "claude":"Claude", "magnific":"Magnific",
         "higgsfield":"Higgsfield", "blender":"Blender", "wordpress":"WordPress",
         "adobe":"Adobe", "n8n":"n8n"}
GRADIENTS = {"lagoon":"Midnight & mint", "rose":"Plum & coral", "iris":"Violet & periwinkle",
             "ocean":"Indigo & sky", "sunset":"Berry & apricot", "jade":"Pine & jade"}


def logo_record(pk, name):
    return {"key":f"custom-{pk}", "name":name, "src":f"/?page=Trainings&software_logo={pk}"}


def library():
    items = [dict(key=k, name=n, src=f"/static/training/logos26/{k}.png") for k,n in LOGOS.items()]
    items.extend(logo_record(*row) for row in SoftwareLogo.objects.order_by("name").values_list("pk","name"))
    return {item["key"]: item for item in items}


def logo_image(pk):
    if not pk.isdecimal() or len(pk)>18:
        return HttpResponse(status=404)
    logo = get_object_or_404(SoftwareLogo, pk=pk)
    return HttpResponse(bytes(logo.image), content_type="image/png",
                        headers={"Cache-Control":"private, max-age=86400"})


def upload(request):
    name = request.POST.get("name","").strip()
    file = request.FILES.get("logo")
    if not name or len(name)>55 or not file or file.size>2*1024**2:
        return JsonResponse({"error":"Enter a name and choose an image up to 2 MB."}, status=400)
    if name.casefold() in {n.casefold() for n in LOGOS.values()} or SoftwareLogo.objects.filter(name__iexact=name).exists():
        return JsonResponse({"error":"This logo name is already in the library."}, status=400)
    try:
        with Image.open(file, formats=["PNG","JPEG","WEBP"]) as image:
            if image.width*image.height > 12000000:
                raise ValueError
            image.thumbnail((256,256))
            buf = BytesIO()
            ImageOps.exif_transpose(image).convert("RGBA").save(buf,"PNG")
        with transaction.atomic():
            logo = SoftwareLogo.objects.create(name=name, image=buf.getvalue())
    except (ValueError, OSError, Image.DecompressionBombError, SyntaxError, IntegrityError):
        return JsonResponse({"error":"Choose a unique name and a PNG, JPEG or WebP up to 12 megapixels."},status=400)
    return JsonResponse(logo_record(logo.pk, logo.name))


def tone(course):
    return course.gradient if course.gradient in GRADIENTS else list(GRADIENTS)[((course.pk or 1)-1)%len(GRADIENTS)]
