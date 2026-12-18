#!/usr/bin/env python
import os
import django.core.asgi

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'rag_ui.settings')
application = django.core.asgi.get_asgi_application()
