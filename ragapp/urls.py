from django.urls import path
from . import views

urlpatterns = [
    path('', views.index, name='index'),
    path('query/', views.query, name='query'),
    path('reset/', views.reset, name='reset'),
    path('select/<str:pdf_name>/', views.select_pdf, name='select_pdf'),
    path("repository/", views.repository, name="repository"),
    path("get-compact/", views.get_compact, name="get_compact"),
    path("select-pdfs/", views.select_pdfs, name="select_pdfs"),
    path("deselect/<str:pdf_name>/", views.deselect_pdf, name="deselect_pdf"),
    path("get_bengali/", views.get_bengali, name="get_bengali"),
    path('upload/', views.upload_pdf, name='upload_pdf'),
    path("upload_pdf/", views.upload_pdf, name="upload_pdf"),
    path("upload_simple/", views.upload_pdf_simple, name="upload_pdf_simple"),
    path("delete/<str:pdf_name>/", views.delete_pdf, name="delete_pdf"),
]
