from django import forms

from clinics.provisioning import provision_clinic


class ClinicProvisioningForm(forms.Form):
    name = forms.CharField(label='Clinic name', max_length=160)
    slug = forms.SlugField(
        label='Clinic slug', max_length=100,
        help_text='A unique identifier, such as akram-clinic. Stored in lowercase.',
    )
    username = forms.CharField(label='New administrator username', max_length=150)
    email = forms.EmailField(label='Administrator email', required=False, max_length=254)
    password = forms.CharField(
        label='Initial password', strip=False, max_length=256,
        widget=forms.PasswordInput(attrs={'autocomplete': 'new-password'}),
    )
    password_confirmation = forms.CharField(
        label='Repeat initial password', strip=False, max_length=256,
        widget=forms.PasswordInput(attrs={'autocomplete': 'new-password'}),
    )

    def clean(self):
        cleaned = super().clean()
        if ('password' in cleaned and 'password_confirmation' in cleaned
                and cleaned['password'] != cleaned['password_confirmation']):
            self.add_error('password_confirmation', 'Passwords do not match.')
        return cleaned

    def save(self):
        return provision_clinic(**{
            key: self.cleaned_data[key] for key in ('name', 'slug', 'username', 'email', 'password')
        })
