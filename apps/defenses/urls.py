from django.urls import path

from . import views

app_name = "defenses"

urlpatterns = [
    path(
        "assignments/<int:assignment_pk>/review/<uuid:code>/defense/",
        views.reviewer_question,
        name="reviewer_question",
    ),
    path(
        "submissions/<uuid:code>/defenses/student/", views.student_question, name="student_question"
    ),
    path("submissions/<uuid:code>/defenses/", views.work, name="work"),
    path("submissions/<uuid:code>/defenses/download/", views.download, name="download"),
    path("submissions/<uuid:code>/defenses/create/", views.create, name="create"),
    path(
        "submissions/<uuid:code>/defenses/reviewers/<uuid:review_code>/",
        views.reviewer_create,
        name="reviewer_create",
    ),
    path("submissions/<uuid:code>/defenses/<int:pk>/", views.detail, name="detail"),
    path("submissions/<uuid:code>/defenses/<int:pk>/generate/", views.generate, name="generate"),
    path("submissions/<uuid:code>/defenses/<int:pk>/change/", views.change, name="change"),
]
