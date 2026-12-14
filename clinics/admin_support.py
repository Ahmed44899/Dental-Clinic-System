from django.contrib import messages
from django.contrib.admin import AdminSite
from django.core.exceptions import ValidationError
from django.http import HttpResponseNotAllowed
from django.shortcuts import redirect
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils.decorators import method_decorator
from django.views.decorators.debug import sensitive_post_parameters


class PlatformAdminSite(AdminSite):
    index_template = 'clinics/platform_index.html'

    def has_permission(self, request):
        return bool(request.user.is_active and request.user.is_staff and request.user.is_superuser)

    def get_urls(self):
        return [
            path('create-clinic/', self.admin_view(self.create_clinic), name='create_clinic'),
            *super().get_urls(),
        ]

    @method_decorator(sensitive_post_parameters('password', 'password_confirmation'))
    def create_clinic(self, request):
        from clinics.forms import ClinicProvisioningForm

        if request.method not in {'GET', 'POST'}:
            return HttpResponseNotAllowed(['GET', 'POST'])
        form = ClinicProvisioningForm(request.POST if request.method == 'POST' else None)
        if request.method == 'POST' and form.is_valid():
            try:
                clinic, user = form.save()
            except ValidationError as error:
                form.add_error(None, error.messages)
            else:
                messages.success(request, f'Created {clinic.name}. {user.username} can sign in to the clinic dashboard.')
                return redirect(reverse('admin:index', current_app=self.name))
        request.current_app = self.name
        return TemplateResponse(request, 'clinics/create_clinic.html', {
            **self.each_context(request),
            'title': 'Create clinic',
            'form': form,
        })


class ReadOnlyClinicalAdminMixin:
    # Clinical mutations must go through the validated clinic APIs.
    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
