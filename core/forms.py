from django import forms
from django.core.files.uploadedfile import UploadedFile
from django.urls import reverse
from .models import WorkOrder, Client, Contact, ContactPhone, Device, Ticket, RepairType, HelpTopic, SLAPlan, KBCategory, KBArticle, Mileage, SiteSettings, Prospect, Estimate, DeviceType, Contract, SendingAddress
from .shop_time import shop_timezone, time_zone_choices


MAX_LOGO_DIMENSION = 2000  # px on either side — generous; we display-fit anything under this


def validate_logo_upload(f):
    """Reject a newly-uploaded logo larger than MAX_LOGO_DIMENSION on either side.
    Only fresh uploads are checked; an existing stored file passes through untouched."""
    if not isinstance(f, UploadedFile):
        return f
    from PIL import Image
    try:
        img = Image.open(f)
        w, h = img.size
        f.seek(0)
    except Exception:
        raise forms.ValidationError('That file does not appear to be a valid image.')
    if w > MAX_LOGO_DIMENSION or h > MAX_LOGO_DIMENSION:
        raise forms.ValidationError(
            f'Image can be no larger than {MAX_LOGO_DIMENSION} × {MAX_LOGO_DIMENSION} px '
            f'(yours is {w} × {h}). Please downsize it and re-upload.'
        )
    return f


class WorkOrderForm(forms.ModelForm):
    apply_checklist = forms.BooleanField(
        required=False,
        initial=False,
        label='Apply default checklist for selected repair type',
        widget=forms.CheckboxInput(attrs={'class': 'h-4 w-4 text-blue-600 border-gray-300 rounded'}),
    )

    class Meta:
        model = WorkOrder
        fields = [
            'client', 'contact', 'device', 'repair_type', 'reported_problem', 'assigned_to',
            'service_type', 'status', 'priority', 'scheduled_date',
            'time_spent_minutes', 'invoice_ninja_ref',
            'cpu', 'ram', 'storage',
            'notes_customer_visible', 'notes_internal',
        ]
        widgets = {
            'client': forms.Select(attrs={'class': 'w-full px-3 py-2 border border-gray-300 rounded-md shadow-sm focus:outline-none focus:ring-blue-500 focus:border-blue-500'}),
            'contact': forms.Select(attrs={'class': 'w-full px-3 py-2 border border-gray-300 rounded-md shadow-sm focus:outline-none focus:ring-blue-500 focus:border-blue-500'}),
            'device': forms.Select(attrs={'class': 'w-full px-3 py-2 border border-gray-300 rounded-md shadow-sm focus:outline-none focus:ring-blue-500 focus:border-blue-500'}),
            'repair_type': forms.Select(attrs={'class': 'w-full px-3 py-2 border border-gray-300 rounded-md shadow-sm focus:outline-none focus:ring-blue-500 focus:border-blue-500'}),
            'reported_problem': forms.Textarea(attrs={'class': 'w-full px-3 py-2 border border-gray-300 rounded-md shadow-sm focus:outline-none focus:ring-blue-500 focus:border-blue-500', 'rows': 3, 'placeholder': "What the client reported, plus anything else they asked us to check."}),
            'assigned_to': forms.Select(attrs={'class': 'w-full px-3 py-2 border border-gray-300 rounded-md shadow-sm focus:outline-none focus:ring-blue-500 focus:border-blue-500'}),
            'service_type': forms.Select(attrs={'class': 'w-full px-3 py-2 border border-gray-300 rounded-md shadow-sm focus:outline-none focus:ring-blue-500 focus:border-blue-500'}),
            'status': forms.Select(attrs={'class': 'w-full px-3 py-2 border border-gray-300 rounded-md shadow-sm focus:outline-none focus:ring-blue-500 focus:border-blue-500'}),
            'priority': forms.Select(attrs={'class': 'w-full px-3 py-2 border border-gray-300 rounded-md shadow-sm focus:outline-none focus:ring-blue-500 focus:border-blue-500'}),
            'scheduled_date': forms.DateInput(attrs={'class': 'w-full px-3 py-2 border border-gray-300 rounded-md shadow-sm focus:outline-none focus:ring-blue-500 focus:border-blue-500', 'type': 'date'}),
            'time_spent_minutes': forms.NumberInput(attrs={'class': 'w-full px-3 py-2 border border-gray-300 rounded-md shadow-sm focus:outline-none focus:ring-blue-500 focus:border-blue-500'}),
            'invoice_ninja_ref': forms.TextInput(attrs={'class': 'w-full px-3 py-2 border border-gray-300 rounded-md shadow-sm focus:outline-none focus:ring-blue-500 focus:border-blue-500', 'placeholder': 'e.g. INV-0042'}),
            'cpu': forms.TextInput(attrs={'class': 'w-full px-3 py-2 border border-gray-300 rounded-md shadow-sm focus:outline-none focus:ring-blue-500 focus:border-blue-500', 'placeholder': 'e.g. Intel Core i7-1185G7'}),
            'ram': forms.TextInput(attrs={'class': 'w-full px-3 py-2 border border-gray-300 rounded-md shadow-sm focus:outline-none focus:ring-blue-500 focus:border-blue-500', 'placeholder': 'e.g. 16 GB'}),
            'storage': forms.TextInput(attrs={'class': 'w-full px-3 py-2 border border-gray-300 rounded-md shadow-sm focus:outline-none focus:ring-blue-500 focus:border-blue-500', 'placeholder': 'e.g. 512 GB SSD'}),
            'notes_customer_visible': forms.Textarea(attrs={'class': 'w-full px-3 py-2 border border-gray-300 rounded-md shadow-sm focus:outline-none focus:ring-blue-500 focus:border-blue-500', 'rows': 4}),
            'notes_internal': forms.Textarea(attrs={'class': 'w-full px-3 py-2 border border-gray-300 rounded-md shadow-sm focus:outline-none focus:ring-blue-500 focus:border-blue-500', 'rows': 4}),
        }

    def __init__(self, *args, client_id=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['client'].queryset = Client.objects.filter(is_active=True).order_by('name')
        self.fields['client'].required = False
        from .models import User, StatusDefinition
        self.fields['assigned_to'].queryset = User.objects.filter(is_active=True).order_by('first_name', 'last_name')
        self.fields['assigned_to'].required = False
        self.fields['contact'].required = False
        self.fields['device'].required = False
        self.fields['repair_type'].required = False
        self.fields['scheduled_date'].required = False
        self.fields['time_spent_minutes'].required = False
        self.fields['invoice_ninja_ref'].required = False
        self.fields['cpu'].required = False
        self.fields['ram'].required = False
        self.fields['storage'].required = False
        # Dynamic status choices from StatusDefinition
        wo_statuses = list(StatusDefinition.objects.filter(
            entity_type='workorder', is_active=True
        ).order_by('sort_order').values_list('slug', 'label'))
        self.fields['status'] = forms.ChoiceField(
            choices=wo_statuses,
            widget=forms.Select(attrs={'class': 'w-full px-3 py-2 border border-gray-300 rounded-md shadow-sm focus:outline-none focus:ring-blue-500 focus:border-blue-500'}),
        )

        if client_id:
            self.fields['contact'].queryset = Contact.objects.filter(
                client_id=client_id
            ).order_by('last_name', 'first_name')
            self.fields['device'].queryset = Device.objects.filter(
                client_id=client_id
            ).order_by('name')
        elif self.instance and self.instance.pk:
            self.fields['contact'].queryset = Contact.objects.filter(
                client=self.instance.client
            ).order_by('last_name', 'first_name')
            # A walk-in WO's device has no client either — scope to the same
            # unclaimed pool so a previously-created walk-in device is reselectable.
            self.fields['device'].queryset = Device.objects.filter(
                client=self.instance.client
            ).order_by('name')
        else:
            self.fields['contact'].queryset = Contact.objects.none()
            self.fields['device'].queryset = Device.objects.filter(client__isnull=True).order_by('name')


class ClientForm(forms.ModelForm):
    class Meta:
        model = Client
        fields = [
            'name', 'client_type', 'email', 'phone',
            'address_line1', 'address_line2', 'address_city', 'address_state', 'address_zip',
            'notes', 'is_active', 'is_managed', 'monthly_amount', 'billing_day',
        ]
        widgets = {
            'name': forms.TextInput(attrs={'class': 'w-full px-3 py-2 border border-gray-300 rounded-md shadow-sm focus:outline-none focus:ring-blue-500 focus:border-blue-500'}),
            'is_managed': forms.CheckboxInput(attrs={'class': 'h-4 w-4 text-blue-600 border-gray-300 rounded'}),
            'monthly_amount': forms.NumberInput(attrs={'class': 'w-full px-3 py-2 border border-gray-300 rounded-md shadow-sm focus:outline-none focus:ring-blue-500 focus:border-blue-500', 'step': '0.01', 'min': '0', 'placeholder': 'Optional'}),
            'billing_day': forms.NumberInput(attrs={'class': 'w-full px-3 py-2 border border-gray-300 rounded-md shadow-sm focus:outline-none focus:ring-blue-500 focus:border-blue-500', 'min': '1', 'max': '31'}),
            'email': forms.EmailInput(attrs={'class': 'w-full px-3 py-2 border border-gray-300 rounded-md shadow-sm focus:outline-none focus:ring-blue-500 focus:border-blue-500'}),
            'phone': forms.TextInput(attrs={'class': 'w-full px-3 py-2 border border-gray-300 rounded-md shadow-sm focus:outline-none focus:ring-blue-500 focus:border-blue-500'}),
            'address_line1': forms.TextInput(attrs={'class': 'w-full px-3 py-2 border border-gray-300 rounded-md shadow-sm focus:outline-none focus:ring-blue-500 focus:border-blue-500', 'placeholder': 'Street address'}),
            'address_line2': forms.TextInput(attrs={'class': 'w-full px-3 py-2 border border-gray-300 rounded-md shadow-sm focus:outline-none focus:ring-blue-500 focus:border-blue-500', 'placeholder': 'Apt, Suite, etc. (optional)'}),
            'address_city': forms.TextInput(attrs={'class': 'w-full px-3 py-2 border border-gray-300 rounded-md shadow-sm focus:outline-none focus:ring-blue-500 focus:border-blue-500'}),
            'address_state': forms.TextInput(attrs={'class': 'w-full px-3 py-2 border border-gray-300 rounded-md shadow-sm focus:outline-none focus:ring-blue-500 focus:border-blue-500', 'maxlength': '2', 'placeholder': 'OR'}),
            'address_zip': forms.TextInput(attrs={'class': 'w-full px-3 py-2 border border-gray-300 rounded-md shadow-sm focus:outline-none focus:ring-blue-500 focus:border-blue-500'}),
            'notes': forms.Textarea(attrs={'class': 'w-full px-3 py-2 border border-gray-300 rounded-md shadow-sm focus:outline-none focus:ring-blue-500 focus:border-blue-500', 'rows': 3}),
            'client_type': forms.Select(attrs={'class': 'w-full px-3 py-2 border border-gray-300 rounded-md shadow-sm focus:outline-none focus:ring-blue-500 focus:border-blue-500'}),
            'is_active': forms.CheckboxInput(attrs={'class': 'h-4 w-4 text-blue-600 border-gray-300 rounded'}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # billing_day only matters for managed clients; tolerate an omitted/blank
        # value by falling back to the model default rather than erroring the form.
        self.fields['billing_day'].required = False

    def clean_billing_day(self):
        return self.cleaned_data.get('billing_day') or 1


_PROSPECT_INPUT = ('w-full px-3 py-2 border border-gray-300 rounded-md shadow-sm '
                   'focus:outline-none focus:ring-blue-500 focus:border-blue-500')


class ProspectForm(forms.ModelForm):
    class Meta:
        model = Prospect
        fields = [
            'contact_first_name', 'contact_last_name', 'company', 'client_type',
            'email', 'phone', 'status', 'notes',
        ]
        widgets = {
            'contact_first_name': forms.TextInput(attrs={'class': _PROSPECT_INPUT}),
            'contact_last_name': forms.TextInput(attrs={'class': _PROSPECT_INPUT}),
            'company': forms.TextInput(attrs={'class': _PROSPECT_INPUT, 'placeholder': 'Optional for individuals'}),
            'client_type': forms.Select(attrs={'class': _PROSPECT_INPUT}),
            'email': forms.EmailInput(attrs={'class': _PROSPECT_INPUT}),
            'phone': forms.TextInput(attrs={'class': _PROSPECT_INPUT}),
            'status': forms.Select(attrs={'class': _PROSPECT_INPUT}),
            'notes': forms.Textarea(attrs={'class': _PROSPECT_INPUT, 'rows': 3}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['contact_last_name'].required = False
        self.fields['company'].required = False

    def clean(self):
        cleaned = super().clean()
        if cleaned.get('client_type') == 'business' and not cleaned.get('company'):
            self.add_error('company', 'Company name is required for a business prospect.')
        return cleaned


class EstimateForm(forms.ModelForm):
    class Meta:
        model = Estimate
        fields = [
            'client', 'prospect', 'ticket', 'contact', 'device',
            'scope', 'expires_on',
        ]
        widgets = {
            'client': forms.Select(attrs={'class': _PROSPECT_INPUT}),
            'prospect': forms.Select(attrs={'class': _PROSPECT_INPUT}),
            'ticket': forms.Select(attrs={'class': _PROSPECT_INPUT}),
            'contact': forms.Select(attrs={'class': _PROSPECT_INPUT}),
            'device': forms.Select(attrs={'class': _PROSPECT_INPUT}),
            'scope': forms.Textarea(attrs={'class': _PROSPECT_INPUT, 'rows': 4, 'placeholder': "What we're quoting…"}),
            'expires_on': forms.DateInput(attrs={'class': _PROSPECT_INPUT, 'type': 'date'}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for f in ('client', 'prospect', 'ticket', 'contact', 'device', 'expires_on'):
            self.fields[f].required = False
        # Auto-save wiring for the Estimate detail page's Details card — each
        # field saves independently via EstimateQuickUpdateView (selects on
        # change, Scope on blur), same pattern as SaleForm's Customer card.
        # This form is only used to render those widgets now; saving happens
        # field-by-field in the view, not via form.save(), so the exclusivity
        # rule below is enforced procedurally there instead of by clean().
        if self.instance.pk:
            post_url = reverse('core:estimate_quick_update', args=[self.instance.pk])
            hx_common = {
                'hx-post': post_url,
                'hx-target': '#estimate-details-card',
                'hx-swap': 'outerHTML',
            }
            for f in ('client', 'prospect', 'ticket', 'contact', 'device'):
                self.fields[f].widget.attrs.update({**hx_common, 'hx-trigger': 'change'})
            self.fields['expires_on'].widget.attrs.update({**hx_common, 'hx-trigger': 'change'})
            self.fields['scope'].widget.attrs.update({**hx_common, 'hx-trigger': 'blur'})

    def clean(self):
        cleaned = super().clean()
        client = cleaned.get('client')
        prospect = cleaned.get('prospect')
        if bool(client) == bool(prospect):
            self.add_error('client', 'Choose exactly one of Client or Prospect.')
            self.add_error('prospect', 'Choose exactly one of Client or Prospect.')
        return cleaned


class SaleForm(forms.ModelForm):
    class Meta:
        from .models import Sale
        model = Sale
        fields = ['client', 'notes']
        widgets = {
            'client': forms.Select(attrs={'class': _PROSPECT_INPUT}),
            'notes': forms.Textarea(attrs={'class': _PROSPECT_INPUT, 'rows': 3, 'placeholder': 'Optional notes…'}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['client'].required = False
        self.fields['notes'].required = False
        # Auto-save wiring for the Sale detail page's Customer card: Client
        # saves on change, Notes on blur — no separate Save button, no edit
        # toggle. Baked into the widgets here since this form has exactly one
        # consumer (the customer card), so hx-* attrs belong with the field
        # definitions rather than duplicated in the template.
        if self.instance.pk:
            post_url = reverse('core:sale_quick_update', args=[self.instance.pk])
            hx_common = {
                'hx-post': post_url,
                'hx-target': '#sale-customer-card',
                'hx-swap': 'outerHTML',
            }
            self.fields['client'].widget.attrs.update({**hx_common, 'hx-trigger': 'change'})
            self.fields['notes'].widget.attrs.update({**hx_common, 'hx-trigger': 'blur'})


class SaleCheckoutForm(forms.ModelForm):
    """Record how a counter sale was paid. Amount pre-fills from the line-items
    total (server-computed) but stays editable — Mike keys the record himself."""
    class Meta:
        from .models import Sale
        model = Sale
        fields = ['payment_method', 'amount', 'reference']
        widgets = {
            'payment_method': forms.Select(attrs={'class': _PROSPECT_INPUT}),
            'amount': forms.NumberInput(attrs={'class': _PROSPECT_INPUT, 'step': '0.01', 'min': '0.01'}),
            'reference': forms.TextInput(attrs={'class': _PROSPECT_INPUT, 'placeholder': 'Check # or card confirmation (optional)'}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['payment_method'].required = True
        # 'no_charge' is a settlement action with its own button, not a way to pay a
        # priced sale — keep it out of the paid-checkout dropdown (no blank option).
        self.fields['payment_method'].choices = [
            c for c in self._meta.model.PAYMENT_METHOD_CHOICES if c[0] != 'no_charge'
        ]
        self.fields['amount'].required = True
        self.fields['reference'].required = False

    def clean_amount(self):
        amount = self.cleaned_data.get('amount')
        if amount is None or amount <= 0:
            raise forms.ValidationError('Enter the amount paid (greater than zero).')
        return amount


class DeviceForm(forms.ModelForm):
    class Meta:
        model = Device
        fields = [
            'client', 'assigned_contact', 'name', 'device_type', 'repair_type',
            'manufacturer', 'model', 'serial_number',
            'os', 'os_version', 'cpu', 'ram', 'storage', 'condition_at_intake',
            'contract', 'notes', 'is_active',
        ]
        widgets = {
            'client': forms.Select(attrs={'class': 'w-full px-3 py-2 border border-gray-300 rounded-md shadow-sm focus:outline-none focus:ring-blue-500 focus:border-blue-500'}),
            'assigned_contact': forms.Select(attrs={'class': 'w-full px-3 py-2 border border-gray-300 rounded-md shadow-sm focus:outline-none focus:ring-blue-500 focus:border-blue-500'}),
            'name': forms.TextInput(attrs={'class': 'w-full px-3 py-2 border border-gray-300 rounded-md shadow-sm focus:outline-none focus:ring-blue-500 focus:border-blue-500', 'placeholder': "e.g. Mike's Laptop"}),
            'device_type': forms.Select(attrs={'class': 'w-full px-3 py-2 border border-gray-300 rounded-md shadow-sm focus:outline-none focus:ring-blue-500 focus:border-blue-500'}),
            'repair_type': forms.Select(attrs={'class': 'w-full px-3 py-2 border border-gray-300 rounded-md shadow-sm focus:outline-none focus:ring-blue-500 focus:border-blue-500'}),
            'manufacturer': forms.TextInput(attrs={'class': 'w-full px-3 py-2 border border-gray-300 rounded-md shadow-sm focus:outline-none focus:ring-blue-500 focus:border-blue-500'}),
            'model': forms.TextInput(attrs={'class': 'w-full px-3 py-2 border border-gray-300 rounded-md shadow-sm focus:outline-none focus:ring-blue-500 focus:border-blue-500'}),
            'serial_number': forms.TextInput(attrs={'class': 'w-full px-3 py-2 border border-gray-300 rounded-md shadow-sm focus:outline-none focus:ring-blue-500 focus:border-blue-500'}),
            'os': forms.Select(attrs={'class': 'w-full px-3 py-2 border border-gray-300 rounded-md shadow-sm focus:outline-none focus:ring-blue-500 focus:border-blue-500'}),
            'os_version': forms.TextInput(attrs={'class': 'w-full px-3 py-2 border border-gray-300 rounded-md shadow-sm focus:outline-none focus:ring-blue-500 focus:border-blue-500', 'placeholder': 'e.g. 11 Pro 10.0.26200.0'}),
            'cpu': forms.TextInput(attrs={'class': 'w-full px-3 py-2 border border-gray-300 rounded-md shadow-sm focus:outline-none focus:ring-blue-500 focus:border-blue-500', 'placeholder': 'e.g. Intel Core i7-1185G7'}),
            'ram': forms.TextInput(attrs={'class': 'w-full px-3 py-2 border border-gray-300 rounded-md shadow-sm focus:outline-none focus:ring-blue-500 focus:border-blue-500', 'placeholder': 'e.g. 16 GB'}),
            'storage': forms.TextInput(attrs={'class': 'w-full px-3 py-2 border border-gray-300 rounded-md shadow-sm focus:outline-none focus:ring-blue-500 focus:border-blue-500', 'placeholder': 'e.g. 512 GB SSD'}),
            'condition_at_intake': forms.Select(attrs={'class': 'w-full px-3 py-2 border border-gray-300 rounded-md shadow-sm focus:outline-none focus:ring-blue-500 focus:border-blue-500'}),
            'contract': forms.Select(attrs={'class': 'w-full px-3 py-2 border border-gray-300 rounded-md shadow-sm focus:outline-none focus:ring-blue-500 focus:border-blue-500'}),
            'notes': forms.Textarea(attrs={'class': 'w-full px-3 py-2 border border-gray-300 rounded-md shadow-sm focus:outline-none focus:ring-blue-500 focus:border-blue-500', 'rows': 3}),
            'is_active': forms.CheckboxInput(attrs={'class': 'h-4 w-4 text-blue-600 border-gray-300 rounded'}),
        }

    def __init__(self, *args, client_id=None, **kwargs):
        super().__init__(*args, **kwargs)
        # Dynamic choices from DeviceType rows, so operator-added types validate
        # without a code change (same pattern as the DB-backed statuses).
        self.fields['device_type'] = forms.ChoiceField(
            choices=list(DeviceType.objects.values_list('slug', 'label')),
            widget=self.fields['device_type'].widget,
        )
        self.fields['client'].queryset = Client.objects.filter(is_active=True).order_by('name')
        # "Covered by" is scoped to the effective client's own contracts; without
        # a client there is nothing to cover the device under.
        self.fields['contract'].required = False
        self.fields['contract'].empty_label = '— Not covered —'
        # The POSTED client wins: an edit can move the device to another client
        # in the same request, and the coverage list must follow it (outside
        # review, Aug 15: scoping only from the instance let a device land on
        # client B still covered by client A's contract).
        posted_client_id = str(self.data.get('client') or '').strip() if self.is_bound else None
        effective_client_id = (posted_client_id or client_id
                               or (self.instance.client_id if self.instance and self.instance.pk else None))
        if effective_client_id:
            self.fields['contract'].queryset = Contract.objects.filter(
                client_id=effective_client_id).order_by('-created_at')
        else:
            self.fields['contract'].queryset = Contract.objects.none()
        self.fields['repair_type'].required = False
        self.fields['assigned_contact'].required = False
        self.fields['manufacturer'].required = False
        self.fields['model'].required = False
        self.fields['serial_number'].required = False
        self.fields['os'].required = False
        self.fields['os_version'].required = False
        self.fields['cpu'].required = False
        self.fields['ram'].required = False
        self.fields['storage'].required = False
        self.fields['condition_at_intake'].required = False
        self.fields['notes'].required = False

        # assigned_contact follows the SAME effective client as contract (posted
        # client first). Round-2 review: it was still scoped from the pre-edit
        # client, so a device moved to client B could keep client A's contact.
        # Every per-client field on this form must derive from one client id.
        if effective_client_id:
            self.fields['assigned_contact'].queryset = Contact.objects.filter(
                client_id=effective_client_id
            ).order_by('last_name', 'first_name')
        else:
            self.fields['assigned_contact'].queryset = Contact.objects.none()

    def clean(self):
        cleaned = super().clean()
        client = cleaned.get('client')
        # Every per-client field on a device must belong to the device's own
        # client. Enforced here, not only by the dropdown querysets, so no
        # request shape (a stale form, a hand-built POST) can cross clients.
        contract = cleaned.get('contract')
        if contract is not None and (client is None or contract.client_id != client.pk):
            self.add_error('contract', 'That contract belongs to a different client. '
                                       'Pick one of this device\'s own client\'s contracts, or leave it uncovered.')
        contact = cleaned.get('assigned_contact')
        if contact is not None and (client is None or contact.client_id != client.pk):
            self.add_error('assigned_contact', 'That contact belongs to a different client. '
                                               'Pick one of this device\'s own client\'s contacts, or leave it blank.')
        return cleaned


class DeviceQuickAddForm(forms.ModelForm):
    """Optional device card embedded on the New Client page — no client/contact
    FK yet since the client doesn't exist until the outer form saves. The whole
    card is skippable: leaving Name blank means no device is created."""
    class Meta:
        model = Device
        fields = [
            'name', 'device_type', 'repair_type',
            'manufacturer', 'model', 'serial_number',
            'os', 'os_version', 'cpu', 'ram', 'storage', 'condition_at_intake',
        ]
        widgets = {
            'name': forms.TextInput(attrs={'class': 'w-full px-3 py-2 border border-gray-300 rounded-md shadow-sm focus:outline-none focus:ring-blue-500 focus:border-blue-500', 'placeholder': "e.g. Mike's Laptop"}),
            'device_type': forms.Select(attrs={'class': 'w-full px-3 py-2 border border-gray-300 rounded-md shadow-sm focus:outline-none focus:ring-blue-500 focus:border-blue-500'}),
            'repair_type': forms.Select(attrs={'class': 'w-full px-3 py-2 border border-gray-300 rounded-md shadow-sm focus:outline-none focus:ring-blue-500 focus:border-blue-500'}),
            'manufacturer': forms.TextInput(attrs={'class': 'w-full px-3 py-2 border border-gray-300 rounded-md shadow-sm focus:outline-none focus:ring-blue-500 focus:border-blue-500'}),
            'model': forms.TextInput(attrs={'class': 'w-full px-3 py-2 border border-gray-300 rounded-md shadow-sm focus:outline-none focus:ring-blue-500 focus:border-blue-500'}),
            'serial_number': forms.TextInput(attrs={'class': 'w-full px-3 py-2 border border-gray-300 rounded-md shadow-sm focus:outline-none focus:ring-blue-500 focus:border-blue-500'}),
            'os': forms.Select(attrs={'class': 'w-full px-3 py-2 border border-gray-300 rounded-md shadow-sm focus:outline-none focus:ring-blue-500 focus:border-blue-500'}),
            'os_version': forms.TextInput(attrs={'class': 'w-full px-3 py-2 border border-gray-300 rounded-md shadow-sm focus:outline-none focus:ring-blue-500 focus:border-blue-500', 'placeholder': 'e.g. 11 Pro 10.0.26200.0'}),
            'cpu': forms.TextInput(attrs={'class': 'w-full px-3 py-2 border border-gray-300 rounded-md shadow-sm focus:outline-none focus:ring-blue-500 focus:border-blue-500', 'placeholder': 'e.g. Intel Core i7-1185G7'}),
            'ram': forms.TextInput(attrs={'class': 'w-full px-3 py-2 border border-gray-300 rounded-md shadow-sm focus:outline-none focus:ring-blue-500 focus:border-blue-500', 'placeholder': 'e.g. 16 GB'}),
            'storage': forms.TextInput(attrs={'class': 'w-full px-3 py-2 border border-gray-300 rounded-md shadow-sm focus:outline-none focus:ring-blue-500 focus:border-blue-500', 'placeholder': 'e.g. 512 GB SSD'}),
            'condition_at_intake': forms.Select(attrs={'class': 'w-full px-3 py-2 border border-gray-300 rounded-md shadow-sm focus:outline-none focus:ring-blue-500 focus:border-blue-500'}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['device_type'] = forms.ChoiceField(
            choices=list(DeviceType.objects.values_list('slug', 'label')),
            widget=self.fields['device_type'].widget,
        )
        for field_name in self.fields:
            self.fields[field_name].required = False



class ContractForm(forms.ModelForm):
    """Create/edit a recurring service Contract. Client is set from URL context on
    create and is not an editable field (a contract belongs to one client for life)."""
    class Meta:
        model = Contract
        fields = ['title', 'status', 'billing_cadence', 'billing_day',
                  'start_date', 'end_date', 'auto_renew', 'renewal_date', 'notes']
        widgets = {
            'title': forms.TextInput(attrs={'class': 'w-full px-3 py-2 border border-gray-300 rounded-md shadow-sm focus:outline-none focus:ring-blue-500 focus:border-blue-500', 'placeholder': 'e.g. Managed Services — Monthly'}),
            'status': forms.Select(attrs={'class': 'w-full px-3 py-2 border border-gray-300 rounded-md shadow-sm focus:outline-none focus:ring-blue-500 focus:border-blue-500'}),
            'billing_cadence': forms.Select(attrs={'class': 'w-full px-3 py-2 border border-gray-300 rounded-md shadow-sm focus:outline-none focus:ring-blue-500 focus:border-blue-500'}),
            'billing_day': forms.NumberInput(attrs={'class': 'w-full px-3 py-2 border border-gray-300 rounded-md shadow-sm focus:outline-none focus:ring-blue-500 focus:border-blue-500', 'min': 1, 'max': 31}),
            'start_date': forms.DateInput(attrs={'class': 'w-full px-3 py-2 border border-gray-300 rounded-md shadow-sm focus:outline-none focus:ring-blue-500 focus:border-blue-500', 'type': 'date'}),
            'end_date': forms.DateInput(attrs={'class': 'w-full px-3 py-2 border border-gray-300 rounded-md shadow-sm focus:outline-none focus:ring-blue-500 focus:border-blue-500', 'type': 'date'}),
            'auto_renew': forms.CheckboxInput(attrs={'class': 'h-4 w-4 text-blue-600 border-gray-300 rounded'}),
            'renewal_date': forms.DateInput(attrs={'class': 'w-full px-3 py-2 border border-gray-300 rounded-md shadow-sm focus:outline-none focus:ring-blue-500 focus:border-blue-500', 'type': 'date'}),
            'notes': forms.Textarea(attrs={'class': 'w-full px-3 py-2 border border-gray-300 rounded-md shadow-sm focus:outline-none focus:ring-blue-500 focus:border-blue-500', 'rows': 3}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field_name in ('start_date', 'end_date', 'renewal_date', 'notes'):
            self.fields[field_name].required = False


SELECT_WIDGET = {'class': 'w-full px-3 py-2 border border-gray-300 rounded-md shadow-sm focus:outline-none focus:ring-blue-500 focus:border-blue-500'}
TEXT_WIDGET = {'class': 'w-full px-3 py-2 border border-gray-300 rounded-md shadow-sm focus:outline-none focus:ring-blue-500 focus:border-blue-500'}
TEXTAREA_WIDGET = {'class': 'w-full px-3 py-2 border border-gray-300 rounded-md shadow-sm focus:outline-none focus:ring-blue-500 focus:border-blue-500', 'rows': 4}


class TicketForm(forms.ModelForm):
    class Meta:
        model = Ticket
        fields = ['client', 'contact', 'device', 'help_topic', 'sla_plan', 'assigned_to', 'subject', 'description', 'source', 'priority', 'status']
        widgets = {
            'client': forms.Select(attrs=SELECT_WIDGET),
            'contact': forms.Select(attrs=SELECT_WIDGET),
            'device': forms.Select(attrs=SELECT_WIDGET),
            'help_topic': forms.Select(attrs=SELECT_WIDGET),
            'sla_plan': forms.Select(attrs=SELECT_WIDGET),
            'assigned_to': forms.Select(attrs=SELECT_WIDGET),
            'subject': forms.TextInput(attrs=TEXT_WIDGET),
            'description': forms.Textarea(attrs=TEXTAREA_WIDGET),
            'source': forms.Select(attrs=SELECT_WIDGET),
            'priority': forms.Select(attrs=SELECT_WIDGET),
            'status': forms.Select(attrs=SELECT_WIDGET),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        from .models import User as UserModel, StatusDefinition
        self.fields['client'].queryset = Client.objects.filter(is_active=True).order_by('name')
        self.fields['contact'].required = False
        # Use POSTed client_id when present so reassigning a ticket to a different client
        # doesn't fail validation (old instance.client_id would scope contacts to the wrong client)
        data = args[0] if args else kwargs.get('data')
        posted_client_id = data.get('client') if data else None
        instance = kwargs.get('instance')
        effective_client_id = posted_client_id or (instance.client_id if instance else None)
        if effective_client_id:
            self.fields['contact'].queryset = Contact.objects.filter(client_id=effective_client_id, is_active=True).order_by('last_name', 'first_name')
            # is_active=True is correct here and matches the HTMX cascade
            # endpoint. The Aug-14 defect (promoted-to-Asset devices vanishing
            # from this picker) is NOT fixed by widening this filter: the ruled
            # fix is the Device/Asset merge, after which promotion no longer
            # retires the Device row and this filter stops hiding real machines.
            # Until that ships, a promoted device stays unpickable on a ticket.
            self.fields['device'].queryset = Device.objects.filter(client_id=effective_client_id, is_active=True).order_by('name')
        else:
            self.fields['contact'].queryset = Contact.objects.none()
            self.fields['device'].queryset = Device.objects.none()
        self.fields['device'].required = False
        self.fields['help_topic'].queryset = HelpTopic.objects.filter(is_active=True).order_by('sort_order', 'name')
        self.fields['help_topic'].required = False
        self.fields['sla_plan'].queryset = SLAPlan.objects.filter(is_active=True).order_by('name')
        self.fields['sla_plan'].required = False
        self.fields['assigned_to'].queryset = UserModel.objects.filter(is_active=True).order_by('first_name', 'last_name')
        self.fields['assigned_to'].required = False
        # The select always submits a value in the browser; a POST that omits it
        # (a partial programmatic edit) keeps the ticket's current priority
        # rather than failing validation on a field the caller never touched.
        self.fields['priority'].required = False
        # Dynamic status choices from StatusDefinition. operator_selectable=False
        # statuses belong to an action, not to a person, so they are not offered.
        ticket_statuses = list(StatusDefinition.objects.filter(
            entity_type='ticket', is_active=True, operator_selectable=True,
        ).order_by('sort_order').values_list('slug', 'label'))
        # The ticket's OWN status is always included, even when it is one of the
        # action-owned ones. A converted ticket must stay editable; without this
        # its current value is not a valid choice and every save of that ticket
        # fails validation on a field the user never touched.
        current = instance.status if instance and instance.pk else None
        if current and current not in dict(ticket_statuses):
            label = StatusDefinition.objects.filter(
                entity_type='ticket', slug=current,
            ).values_list('label', flat=True).first() or current
            ticket_statuses.append((current, label))
        self.fields['status'] = forms.ChoiceField(
            choices=ticket_statuses,
            widget=forms.Select(attrs=SELECT_WIDGET),
        )

    def save(self, commit=True):
        ticket = super().save(commit=False)
        # If SLA assigned, calculate due_at; if cleared, clear due_at
        if ticket.sla_plan_id:
            from django.utils import timezone
            if not ticket.due_at or 'sla_plan' in self.changed_data:
                ticket.due_at = (ticket.created_at or timezone.now()) + timezone.timedelta(
                    hours=ticket.sla_plan.grace_period_hours
                )
                ticket.overdue_acknowledged_by = None
                ticket.overdue_acknowledged_at = None
        else:
            ticket.due_at = None
        if commit:
            ticket.save()
        return ticket

    def clean_priority(self):
        value = self.cleaned_data.get('priority')
        if value:
            return value
        if self.instance and self.instance.pk:
            return self.instance.priority
        return 'normal'


class KBArticleForm(forms.ModelForm):
    class Meta:
        model = KBArticle
        fields = ['title', 'category', 'article_type', 'content', 'is_active', 'is_restricted']
        widgets = {
            'title': forms.TextInput(attrs=TEXT_WIDGET),
            'category': forms.Select(attrs=SELECT_WIDGET),
            'article_type': forms.Select(attrs=SELECT_WIDGET),
            'content': forms.Textarea(attrs={**TEXTAREA_WIDGET, 'rows': 20}),
            'is_active': forms.CheckboxInput(attrs={'class': 'h-4 w-4 text-blue-600 border-gray-300 rounded'}),
            'is_restricted': forms.CheckboxInput(attrs={'class': 'h-4 w-4 text-blue-600 border-gray-300 rounded'}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['category'].queryset = KBCategory.objects.order_by('sort_order', 'name')
        self.fields['category'].required = False


class TicketConvertForm(forms.Form):
    repair_type = forms.ModelChoiceField(
        queryset=RepairType.objects.filter(is_active=True).order_by('name'),
        required=False,
        widget=forms.Select(attrs=SELECT_WIDGET),
    )
    assigned_to = forms.ModelChoiceField(
        queryset=None,
        required=False,
        widget=forms.Select(attrs=SELECT_WIDGET),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        from .models import User
        self.fields['assigned_to'].queryset = User.objects.filter(is_active=True).order_by('first_name', 'last_name')


class TicketQueueForm(forms.ModelForm):
    class Meta:
        from .models import TicketQueue
        model = TicketQueue
        fields = ['name', 'sort_field', 'sort_direction', 'is_active']
        widgets = {
            'name': forms.TextInput(attrs=TEXT_WIDGET),
            'sort_field': forms.Select(attrs=SELECT_WIDGET, choices=[
                ('created_at', 'Date Created'),
                ('updated_at', 'Last Updated'),
                ('due_at', 'Due Date'),
                ('subject', 'Subject'),
            ]),
            'sort_direction': forms.Select(attrs=SELECT_WIDGET),
            'is_active': forms.CheckboxInput(attrs={'class': 'h-4 w-4 text-blue-600 border-gray-300 rounded'}),
        }

    def __init__(self, *args, is_admin=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.is_admin = is_admin
        # owner field only shown to admins (for system queue creation)
        if is_admin:
            from .models import User as UserModel
            self.fields['owner'] = forms.ModelChoiceField(
                queryset=UserModel.objects.filter(is_active=True).order_by('first_name', 'last_name'),
                required=False,
                widget=forms.Select(attrs=SELECT_WIDGET),
                label='Owner (leave blank for system queue)',
            )
            self.Meta.fields = ['name', 'owner', 'sort_field', 'sort_direction', 'is_active']


class MileageForm(forms.ModelForm):
    class Meta:
        model = Mileage
        fields = ['trip_date', 'trip_type', 'miles', 'from_location', 'to_location', 'purpose', 'work_order', 'notes']
        widgets = {
            'trip_date': forms.DateInput(attrs={**TEXT_WIDGET, 'type': 'date'}),
            'trip_type': forms.Select(attrs=SELECT_WIDGET),
            'miles': forms.NumberInput(attrs={**TEXT_WIDGET, 'step': '0.1', 'min': '0'}),
            'from_location': forms.TextInput(attrs=TEXT_WIDGET),
            'to_location': forms.TextInput(attrs=TEXT_WIDGET),
            'purpose': forms.TextInput(attrs=TEXT_WIDGET),
            'work_order': forms.Select(attrs=SELECT_WIDGET),
            'notes': forms.Textarea(attrs={**TEXTAREA_WIDGET, 'rows': 3}),
        }

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['from_location'].required = False
        self.fields['to_location'].required = False
        self.fields['purpose'].required = False
        self.fields['work_order'].required = False
        self.fields['notes'].required = False
        self.fields['work_order'].queryset = WorkOrder.objects.select_related('client').order_by('-created_at')
        self.fields['work_order'].label_from_instance = lambda wo: f'{wo.work_order_number} — {wo.client.name}'


_INPUT = 'w-full px-3 py-2 border border-gray-300 rounded-md shadow-sm focus:outline-none focus:ring-blue-500 focus:border-blue-500'
_TEXTAREA = _INPUT
_CHECK = 'h-4 w-4 text-blue-600 border-gray-300 rounded'


class ContactForm(forms.ModelForm):
    class Meta:
        model = Contact
        fields = ['first_name', 'last_name', 'email', 'phone', 'title', 'is_primary', 'receives_email', 'notes']
        widgets = {
            'first_name': forms.TextInput(attrs={'class': _INPUT}),
            'last_name': forms.TextInput(attrs={'class': _INPUT}),
            'email': forms.EmailInput(attrs={'class': _INPUT}),
            'phone': forms.TextInput(attrs={'class': _INPUT}),
            'title': forms.TextInput(attrs={'class': _INPUT}),
            'is_primary': forms.CheckboxInput(attrs={'class': _CHECK}),
            'receives_email': forms.CheckboxInput(attrs={'class': _CHECK}),
            'notes': forms.Textarea(attrs={'class': _TEXTAREA, 'rows': 2}),
        }


class ContactPhoneForm(forms.ModelForm):
    class Meta:
        model = ContactPhone
        fields = ['number', 'phone_type']
        widgets = {
            'number': forms.TextInput(attrs={'class': _INPUT, 'placeholder': '503-555-1234'}),
            'phone_type': forms.Select(attrs={'class': 'px-3 py-2 border border-gray-300 rounded-md shadow-sm focus:outline-none focus:ring-blue-500 focus:border-blue-500'}),
        }


# ---------------------------------------------------------------------------
# Site Settings — per-tab forms
# ---------------------------------------------------------------------------

_SS_INPUT = 'w-full px-3 py-2 border border-gray-300 rounded-md shadow-sm focus:outline-none focus:ring-blue-500 focus:border-blue-500 text-sm'
_SS_CHECK = 'h-4 w-4 text-blue-600 border-gray-300 rounded'
_SS_SELECT = 'px-3 py-2 border border-gray-300 rounded-md shadow-sm focus:outline-none focus:ring-blue-500 focus:border-blue-500 text-sm'


class SiteSettingsForm(forms.ModelForm):
    """Every Settings card edits one part of the same row, so each saves only its own fields.
    Saving the whole row wrote back every other card's values as they were when this request
    began, undoing anything someone else had saved in between."""

    def save(self, commit=True):
        site = super().save(commit=False)
        if commit:
            many = {f.name for f in site._meta.many_to_many}
            site.save(update_fields=[name for name in self._meta.fields if name not in many])
            self.save_m2m()
        return site


class CompanySettingsForm(SiteSettingsForm):
    class Meta:
        model = SiteSettings
        fields = ['company_name', 'company_address_line1', 'company_address_line2', 'company_phone', 'company_email', 'company_logo']
        widgets = {
            'company_name': forms.TextInput(attrs={'class': _SS_INPUT}),
            'company_address_line1': forms.TextInput(attrs={'class': _SS_INPUT, 'placeholder': '235 Coolidge St.'}),
            'company_address_line2': forms.TextInput(attrs={'class': _SS_INPUT, 'placeholder': 'Silverton, OR 97381'}),
            'company_phone': forms.TextInput(attrs={'class': _SS_INPUT, 'placeholder': '503-555-0100'}),
            'company_email': forms.EmailInput(attrs={'class': _SS_INPUT}),
        }


class TimeZoneForm(SiteSettingsForm):
    """On its own, with its own Save. As one more field of the Company form, saving a new
    phone number also saved whatever zone that page happened to be showing: an older one,
    or the stand-in shown when this server doesn't know the saved zone."""
    time_zone = forms.ChoiceField(label='Time zone')

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # The zone in force, which is not the saved one if this server doesn't know that.
        current = str(shop_timezone())
        self.fields['time_zone'].choices = time_zone_choices(current)
        self.initial['time_zone'] = current
        self.unknown = '' if self.instance.time_zone == current else self.instance.time_zone

    class Meta:
        model = SiteSettings
        fields = ['time_zone']


class OutboundEmailSettingsForm(SiteSettingsForm):
    # Kind → SiteSettings field. One picker per kind of outgoing email on the
    # Outbound Email tab; blank means the default sending address.
    FROM_KIND_FIELDS = [
        ('from_ticket_events', 'Ticket event emails',
         'Auto-responder, replies, status changes, resolved.'),
        ('from_customer_emails', 'Hand-sent customer emails',
         'Templates sent from a work record or customer, and one-click follow-ups.'),
        ('from_quotes', 'Quotes', 'Quote emails from estimates.'),
        ('from_receipts', 'Receipts', 'Receipt emails from sales.'),
        ('from_reports', 'Repair reports', 'Report emails from work orders.'),
        ('from_internal', 'Internal notifications', 'Shop notifications to techs and admins.'),
    ]

    class Meta:
        model = SiteSettings
        fields = [
            'email_enabled', 'email_host', 'email_port', 'email_use_tls',
            'email_username', 'email_password',
            'email_suppression_patterns',
            'notify_new_ticket', 'notify_new_ticket_users',
            'from_ticket_events', 'from_customer_emails', 'from_quotes',
            'from_receipts', 'from_reports', 'from_internal',
        ]
        widgets = {
            'email_enabled': forms.CheckboxInput(attrs={'class': _SS_CHECK}),
            'email_host': forms.TextInput(attrs={'class': _SS_INPUT, 'placeholder': 'mail.yourdomain.com'}),
            'email_port': forms.NumberInput(attrs={'class': _SS_INPUT}),
            'email_use_tls': forms.CheckboxInput(attrs={'class': _SS_CHECK}),
            'email_username': forms.TextInput(attrs={'class': _SS_INPUT}),
            'email_password': forms.PasswordInput(attrs={'class': _SS_INPUT}, render_value=True),
            'email_suppression_patterns': forms.Textarea(attrs={'class': _SS_INPUT, 'rows': 5}),
            'notify_new_ticket': forms.CheckboxInput(attrs={'class': _SS_CHECK}),
            'notify_new_ticket_users': forms.CheckboxSelectMultiple(attrs={'class': 'form-check-input'}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        from .models import User, SendingAddress
        field = self.fields['notify_new_ticket_users']
        # No email address, no checkbox: a recipient who can never receive the
        # notification would silently satisfy the list while nobody is told.
        field.queryset = (User.objects.filter(is_active=True).exclude(email='')
                          .order_by('first_name', 'username'))
        field.label_from_instance = lambda u: f'{u.get_full_name() or u.username} ({u.email})'
        default = SendingAddress.get_default()
        default_label = f'Default ({default.email})' if default else 'Default sending address'
        for name, _, _ in self.FROM_KIND_FIELDS:
            f = self.fields[name]
            f.queryset = SendingAddress.objects.all()
            f.empty_label = default_label
            f.widget.attrs['class'] = 'form-select'
            f.label_from_instance = lambda a: a.label

    def from_kind_fields(self):
        """(bound field, label, hint) per kind, for the Outbound Email tab."""
        return [(self[name], label, hint) for name, label, hint in self.FROM_KIND_FIELDS]


class SendingAddressForm(forms.ModelForm):
    """One sending address row (Settings > Outbound Email). The optional login
    fields are for mail hosts that refuse a From that does not match the
    authenticated account; blank rides the main outbound server."""

    class Meta:
        model = SendingAddress
        fields = ['display_name', 'email', 'is_default',
                  'smtp_host', 'smtp_port', 'smtp_use_tls', 'smtp_username', 'smtp_password']
        widgets = {
            'display_name': forms.TextInput(attrs={'class': _SS_INPUT, 'placeholder': 'Shamrock Sales'}),
            'email': forms.EmailInput(attrs={'class': _SS_INPUT, 'placeholder': 'sales@yourdomain.com'}),
            'is_default': forms.CheckboxInput(attrs={'class': _SS_CHECK}),
            'smtp_host': forms.TextInput(attrs={'class': _SS_INPUT, 'placeholder': 'Blank = main SMTP host'}),
            'smtp_port': forms.NumberInput(attrs={'class': _SS_INPUT, 'placeholder': 'Blank = main port'}),
            'smtp_use_tls': forms.CheckboxInput(attrs={'class': _SS_CHECK}),
            'smtp_username': forms.TextInput(attrs={'class': _SS_INPUT, 'placeholder': 'Blank = main username'}),
            'smtp_password': forms.PasswordInput(attrs={'class': _SS_INPUT}, render_value=True),
        }

    def clean(self):
        cleaned = super().clean()
        # An own host must bring its own login: sending the MAIN server's
        # credentials to whatever host was typed here would hand the shop's
        # real SMTP password to a wrong or hostile machine on one typo.
        if cleaned.get('smtp_host') and not (cleaned.get('smtp_username') and cleaned.get('smtp_password')):
            raise forms.ValidationError(
                'An address with its own SMTP host needs its own username and '
                'password; the main server login is never used on a different host.')
        return cleaned


class InboundEmailSettingsForm(SiteSettingsForm):
    class Meta:
        model = SiteSettings
        fields = [
            'inbound_email_enabled', 'inbound_protocol', 'inbound_host', 'inbound_port',
            'inbound_ssl', 'inbound_username', 'inbound_password', 'inbound_folder',
            'inbound_delete_after_fetch', 'strip_quoted_replies',
            'inbound_default_client_name', 'ticket_reopen_window_days',
        ]
        widgets = {
            'inbound_email_enabled': forms.CheckboxInput(attrs={'class': _SS_CHECK}),
            'inbound_protocol': forms.Select(attrs={'class': _SS_SELECT}),
            'inbound_host': forms.TextInput(attrs={'class': _SS_INPUT, 'placeholder': 'mail.yourdomain.com'}),
            'inbound_port': forms.NumberInput(attrs={'class': _SS_INPUT}),
            'inbound_ssl': forms.CheckboxInput(attrs={'class': _SS_CHECK}),
            'inbound_username': forms.TextInput(attrs={'class': _SS_INPUT}),
            'inbound_password': forms.PasswordInput(attrs={'class': _SS_INPUT}, render_value=True),
            'inbound_folder': forms.TextInput(attrs={'class': _SS_INPUT}),
            'inbound_delete_after_fetch': forms.CheckboxInput(attrs={'class': _SS_CHECK}),
            'strip_quoted_replies': forms.CheckboxInput(attrs={'class': _SS_CHECK}),
            'inbound_default_client_name': forms.TextInput(attrs={'class': _SS_INPUT, 'placeholder': 'Walk-in / Unknown'}),
            'ticket_reopen_window_days': forms.NumberInput(attrs={'class': _SS_INPUT, 'min': 1}),
        }


class AttachmentSettingsForm(SiteSettingsForm):
    class Meta:
        model = SiteSettings
        fields = [
            'max_attachment_size_mb', 'blocked_extensions', 'storage_backend',
            'local_storage_path', 's3_bucket_name', 's3_access_key', 's3_secret_key',
            's3_endpoint_url', 's3_region',
        ]
        widgets = {
            'max_attachment_size_mb': forms.NumberInput(attrs={'class': _SS_INPUT}),
            'blocked_extensions': forms.TextInput(attrs={'class': _SS_INPUT}),
            'storage_backend': forms.Select(attrs={'class': _SS_SELECT}),
            'local_storage_path': forms.TextInput(attrs={'class': _SS_INPUT}),
            's3_bucket_name': forms.TextInput(attrs={'class': _SS_INPUT}),
            's3_access_key': forms.TextInput(attrs={'class': _SS_INPUT}),
            's3_secret_key': forms.PasswordInput(attrs={'class': _SS_INPUT}, render_value=True),
            's3_endpoint_url': forms.TextInput(attrs={'class': _SS_INPUT, 'placeholder': 'https://s3.us-west-001.backblazeb2.com'}),
            's3_region': forms.TextInput(attrs={'class': _SS_INPUT}),
        }


class SecuritySettingsForm(SiteSettingsForm):
    class Meta:
        model = SiteSettings
        fields = ['require_mfa']
        widgets = {
            'require_mfa': forms.CheckboxInput(attrs={'class': _SS_CHECK}),
        }


class MileageSettingsForm(SiteSettingsForm):
    class Meta:
        model = SiteSettings
        fields = ['google_maps_api_key', 'shop_address']
        widgets = {
            'google_maps_api_key': forms.TextInput(attrs={'class': _SS_INPUT, 'placeholder': 'AIza...'}),
            'shop_address': forms.TextInput(attrs={'class': _SS_INPUT, 'placeholder': '235 Coolidge St. Silverton Oregon 97381'}),
        }


class InvoiceNinjaSettingsForm(SiteSettingsForm):
    class Meta:
        model = SiteSettings
        fields = ['invoice_ninja_enabled', 'invoice_ninja_url', 'invoice_ninja_token']
        widgets = {
            'invoice_ninja_enabled': forms.CheckboxInput(attrs={'class': 'h-4 w-4 text-blue-600 border-gray-300 rounded'}),
            'invoice_ninja_url': forms.TextInput(attrs={'class': _SS_INPUT, 'placeholder': 'https://invoicing.co'}),
            'invoice_ninja_token': forms.PasswordInput(attrs={'class': _SS_INPUT, 'placeholder': '••••••••'}, render_value=True),
        }


_WEEKDAY_TOKENS = {'mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun'}


class BackupSettingsForm(SiteSettingsForm):
    class Meta:
        model = SiteSettings
        fields = [
            'backup_onsite_enabled', 'backup_onsite_host', 'backup_onsite_share',
            'backup_onsite_username', 'backup_onsite_password', 'backup_onsite_folder',
            'backup_onsite_retention_mode', 'backup_onsite_retention_value',
            'backup_onsite_schedule_days', 'backup_onsite_schedule_times',
            'backup_offsite_enabled',
            'backup_s3_endpoint', 'backup_s3_region', 'backup_s3_bucket', 'backup_s3_path',
            'backup_s3_access_key', 'backup_s3_secret_key',
            'backup_offsite_retention_mode', 'backup_offsite_retention_value',
            'backup_offsite_schedule_days', 'backup_offsite_schedule_times',
        ]
        widgets = {
            'backup_onsite_enabled': forms.CheckboxInput(attrs={'class': _SS_CHECK, 'x-model': 'onsite'}),
            'backup_onsite_host': forms.TextInput(attrs={'class': _SS_INPUT, 'placeholder': '192.0.2.50'}),
            'backup_onsite_share': forms.TextInput(attrs={'class': _SS_INPUT, 'placeholder': 'VM'}),
            'backup_onsite_username': forms.TextInput(attrs={'class': _SS_INPUT, 'placeholder': 'mike'}),
            'backup_onsite_password': forms.PasswordInput(attrs={'class': _SS_INPUT, 'placeholder': '••••••••'}, render_value=True),
            'backup_onsite_folder': forms.TextInput(attrs={'class': _SS_INPUT, 'placeholder': 'mb-backups (optional)'}),
            'backup_onsite_retention_mode': forms.Select(attrs={'class': _SS_SELECT}),
            'backup_onsite_retention_value': forms.NumberInput(attrs={'class': _SS_INPUT, 'min': 1}),
            'backup_onsite_schedule_days': forms.TextInput(attrs={'class': _SS_INPUT, 'placeholder': 'daily  (or: mon,tue,wed,thu,fri)'}),
            'backup_onsite_schedule_times': forms.TextInput(attrs={'class': _SS_INPUT, 'placeholder': '06:00,18:00'}),
            'backup_offsite_enabled': forms.CheckboxInput(attrs={'class': _SS_CHECK, 'x-model': 'offsite'}),
            'backup_s3_endpoint': forms.TextInput(attrs={'class': _SS_INPUT, 'placeholder': 's3.us-west-002.backblazeb2.com'}),
            'backup_s3_region': forms.TextInput(attrs={'class': _SS_INPUT, 'placeholder': 'us-west-002 (optional)'}),
            'backup_s3_bucket': forms.TextInput(attrs={'class': _SS_INPUT, 'placeholder': 'my-mb-backups'}),
            'backup_s3_path': forms.TextInput(attrs={'class': _SS_INPUT, 'placeholder': 'murphys-bench (optional)'}),
            'backup_s3_access_key': forms.PasswordInput(attrs={'class': _SS_INPUT, 'placeholder': '••••••••'}, render_value=True),
            'backup_s3_secret_key': forms.PasswordInput(attrs={'class': _SS_INPUT, 'placeholder': '••••••••'}, render_value=True),
            'backup_offsite_retention_mode': forms.Select(attrs={'class': _SS_SELECT}),
            'backup_offsite_retention_value': forms.NumberInput(attrs={'class': _SS_INPUT, 'min': 1}),
            'backup_offsite_schedule_days': forms.TextInput(attrs={'class': _SS_INPUT, 'placeholder': 'daily  (or: mon,wed,fri)'}),
            'backup_offsite_schedule_times': forms.TextInput(attrs={'class': _SS_INPUT, 'placeholder': '02:00'}),
        }

    def _clean_schedule(self, cleaned, days_field, times_field):
        days = (cleaned.get(days_field) or '').strip().lower()
        if days and days != 'daily':
            toks = [t.strip() for t in days.split(',') if t.strip()]
            bad = [t for t in toks if t not in _WEEKDAY_TOKENS]
            if bad or not toks:
                self.add_error(days_field, "Use 'daily' or a comma list of mon,tue,wed,thu,fri,sat,sun.")
            else:
                cleaned[days_field] = ','.join(toks)

        toks = [t.strip() for t in (cleaned.get(times_field) or '').split(',') if t.strip()]
        if not toks:
            self.add_error(times_field, 'Enter at least one run time as HH:MM.')
            return
        norm = []
        for t in toks:
            parts = t.split(':')
            ok = len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit()
            if ok:
                h, m = int(parts[0]), int(parts[1])
                ok = 0 <= h <= 23 and 0 <= m <= 59
            if not ok:
                self.add_error(times_field, f'Invalid time "{t}" — use HH:MM (00:00–23:59).')
                return
            norm.append(f'{h:02d}:{m:02d}')
        cleaned[times_field] = ','.join(norm)

    def clean(self):
        cleaned = super().clean()
        onsite = cleaned.get('backup_onsite_enabled')
        offsite = cleaned.get('backup_offsite_enabled')

        if not onsite and not offsite:
            raise forms.ValidationError(
                'Enable at least one destination (onsite and/or offsite) — the MB server itself '
                'is not a backup destination.'
            )
        if onsite:
            for f, label in [('backup_onsite_host', 'host'), ('backup_onsite_share', 'share'),
                              ('backup_onsite_username', 'username')]:
                if not (cleaned.get(f) or '').strip():
                    self.add_error(f, f'An onsite {label} is required when onsite backup is enabled.')
            self._clean_schedule(cleaned, 'backup_onsite_schedule_days', 'backup_onsite_schedule_times')
        if offsite:
            for f, label in [('backup_s3_endpoint', 'endpoint'), ('backup_s3_bucket', 'bucket')]:
                if not (cleaned.get(f) or '').strip():
                    self.add_error(f, f'An S3 {label} is required when offsite backup is enabled.')
            self._clean_schedule(cleaned, 'backup_offsite_schedule_days', 'backup_offsite_schedule_times')
        return cleaned


_HEX_INPUT = 'w-20 border border-gray-300 rounded px-2 py-1 text-sm font-mono focus:outline-none focus:ring-1 focus:ring-blue-500'


class ColorSettingsForm(SiteSettingsForm):
    class Meta:
        model = SiteSettings
        fields = [
            'site_logo', 'login_logo',
            'color_accent',
            'color_room_register', 'color_room_desk', 'color_room_office',
        ]
        _hex_fields = [
            'color_accent',
            'color_room_register', 'color_room_desk', 'color_room_office',
        ]
        widgets = {f: forms.TextInput(attrs={'class': _HEX_INPUT, 'maxlength': 7, 'placeholder': '#rrggbb'})
                   for f in _hex_fields}

    def clean_site_logo(self):
        return validate_logo_upload(self.cleaned_data.get('site_logo'))

    def clean_login_logo(self):
        return validate_logo_upload(self.cleaned_data.get('login_logo'))


class EmailBrandingForm(SiteSettingsForm):
    """Outgoing-email appearance — independent of the app's look."""
    class Meta:
        model = SiteSettings
        fields = ['email_header_color', 'email_logo']
        widgets = {
            'email_header_color': forms.TextInput(attrs={
                'class': _HEX_INPUT, 'maxlength': 7, 'placeholder': '#rrggbb',
            }),
            'email_logo': forms.ClearableFileInput(attrs={'class': 'text-sm'}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['email_header_color'].required = False
        self.fields['email_logo'].required = False


class SLADefaultsForm(SiteSettingsForm):
    """Client-type default SLA (SLA Plans tab) — drives the response clock every
    new ticket gets at creation, keyed solely on Client.client_type."""
    class Meta:
        model = SiteSettings
        fields = ['default_business_sla', 'default_residential_sla']
        widgets = {
            'default_business_sla': forms.Select(attrs=SELECT_WIDGET),
            'default_residential_sla': forms.Select(attrs=SELECT_WIDGET),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        active_plans = SLAPlan.objects.filter(is_active=True).order_by('name')
        self.fields['default_business_sla'].queryset = active_plans
        self.fields['default_business_sla'].required = False
        self.fields['default_residential_sla'].queryset = active_plans
        self.fields['default_residential_sla'].required = False


# ---------------------------------------------------------------------------
# User management forms
# ---------------------------------------------------------------------------

_INPUT = 'w-full px-3 py-2 border border-gray-300 rounded-md shadow-sm text-sm focus:outline-none focus:ring-blue-500 focus:border-blue-500'

class UserCreateForm(forms.ModelForm):
    password1 = forms.CharField(label='Password', widget=forms.PasswordInput(attrs={'class': _INPUT}))
    password2 = forms.CharField(label='Confirm password', widget=forms.PasswordInput(attrs={'class': _INPUT}))

    class Meta:
        from .models import User as _User
        model = _User
        fields = ['first_name', 'last_name', 'username', 'email', 'phone', 'level', 'role_obj', 'is_staff', 'is_active']
        widgets = {
            'first_name': forms.TextInput(attrs={'class': _INPUT}),
            'last_name': forms.TextInput(attrs={'class': _INPUT}),
            'username': forms.TextInput(attrs={'class': _INPUT}),
            'email': forms.EmailInput(attrs={'class': _INPUT}),
            'phone': forms.TextInput(attrs={'class': _INPUT}),
            'role_obj': forms.Select(attrs={'class': _INPUT}),
            'level': forms.Select(attrs={'class': _INPUT}),
            'is_staff': forms.CheckboxInput(attrs={'class': 'h-4 w-4 text-blue-600 border-gray-300 rounded'}),
            'is_active': forms.CheckboxInput(attrs={'class': 'h-4 w-4 text-blue-600 border-gray-300 rounded'}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        from .models import Role
        self.fields['role_obj'].queryset = Role.objects.all().order_by('name')
        self.fields['role_obj'].required = False
        self.fields['role_obj'].label = 'Role'
        self.fields['is_staff'].label = 'Admin (can access Settings)'
        self.fields['phone'].required = False
        self.fields['email'].required = False

    def clean(self):
        cleaned = super().clean()
        p1 = cleaned.get('password1')
        p2 = cleaned.get('password2')
        if p1 and p1 != p2:
            self.add_error('password2', 'Passwords do not match.')
        return cleaned

    def restrict_for(self, actor):
        """Remove the privilege-granting fields when `actor` is not an admin.

        ⚠ Fields are DELETED, not just hidden or disabled: a disabled input is
        still accepted if it is posted, and this form is reachable by a plain
        POST. Dropping them from self.fields means ModelForm never binds them, so
        the instance keeps whatever it already had.

        Without this, "Manage Users" was a full administrator takeover — tick
        is_staff on your own account, or assign yourself a role that can reach
        Settings, and _is_admin() lets you through. Both were reproduced.
        """
        from core.views import _is_admin, _assignable_roles_for
        if _is_admin(actor):
            return self
        self.fields.pop('is_staff', None)
        if 'role_obj' in self.fields:
            self.fields['role_obj'].queryset = _assignable_roles_for(actor)
        if 'level' in self.fields:
            # ⚠ Escalation level is a permission, not profile decoration.
            # _scope_tickets_for() lets a technician see tickets escalated up to
            # THEIR level, so raising your own level widens what you can read: an
            # L1 delegated manager could set themselves to L3 through this form. Cap
            # the choices at the actor's own level: you cannot grant a reach you
            # do not have.
            self.fields['level'].choices = [
                (value, label) for value, label in self.fields['level'].choices
                if not str(value).isdigit() or int(value) <= actor.level
            ]
        return self

    def save(self, commit=True):
        user = super().save(commit=False)
        user.set_password(self.cleaned_data['password1'])
        if commit:
            user.save()
        return user


class UserEditForm(forms.ModelForm):
    class Meta:
        from .models import User as _User
        model = _User
        fields = ['first_name', 'last_name', 'username', 'email', 'phone', 'level', 'role_obj', 'is_staff', 'is_active']
        widgets = {
            'first_name': forms.TextInput(attrs={'class': _INPUT}),
            'last_name': forms.TextInput(attrs={'class': _INPUT}),
            'username': forms.TextInput(attrs={'class': _INPUT}),
            'email': forms.EmailInput(attrs={'class': _INPUT}),
            'phone': forms.TextInput(attrs={'class': _INPUT}),
            'role_obj': forms.Select(attrs={'class': _INPUT}),
            'level': forms.Select(attrs={'class': _INPUT}),
            'is_staff': forms.CheckboxInput(attrs={'class': 'h-4 w-4 text-blue-600 border-gray-300 rounded'}),
            'is_active': forms.CheckboxInput(attrs={'class': 'h-4 w-4 text-blue-600 border-gray-300 rounded'}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        from .models import Role
        self.fields['role_obj'].queryset = Role.objects.all().order_by('name')
        self.fields['role_obj'].required = False
        self.fields['role_obj'].label = 'Role'
        self.fields['is_staff'].label = 'Admin (can access Settings)'
        self.fields['phone'].required = False
        self.fields['email'].required = False

    def restrict_for(self, actor):
        """Remove the privilege-granting fields when `actor` is not an admin.

        ⚠ Fields are DELETED, not disabled — a disabled input is still honoured
        if it is posted, and this form is reachable by a plain POST. See the twin
        on UserCreateForm; posting is_staff=on to this one once made a non-admin
        user-manager an administrator.
        """
        from core.views import _is_admin, _assignable_roles_for
        if _is_admin(actor):
            return self
        self.fields.pop('is_staff', None)
        if 'role_obj' in self.fields:
            self.fields['role_obj'].queryset = _assignable_roles_for(actor)
        if 'level' in self.fields:
            # ⚠ Escalation level is a permission, not profile decoration.
            # _scope_tickets_for() lets a technician see tickets escalated up to
            # THEIR level, so raising your own level widens what you can read: an
            # L1 delegated manager could set themselves to L3 through this form. Cap
            # the choices at the actor's own level: you cannot grant a reach you
            # do not have.
            self.fields['level'].choices = [
                (value, label) for value, label in self.fields['level'].choices
                if not str(value).isdigit() or int(value) <= actor.level
            ]
        return self


class UserSetPasswordForm(forms.Form):
    password1 = forms.CharField(label='New password', widget=forms.PasswordInput(attrs={'class': _INPUT}))
    password2 = forms.CharField(label='Confirm password', widget=forms.PasswordInput(attrs={'class': _INPUT}))

    def clean(self):
        cleaned = super().clean()
        if cleaned.get('password1') != cleaned.get('password2'):
            self.add_error('password2', 'Passwords do not match.')
        return cleaned


# ---------------------------------------------------------------------------
# Role management form
# ---------------------------------------------------------------------------

class RoleForm(forms.ModelForm):
    class Meta:
        from .models import Role
        model = Role
        fields = [
            'name', 'description',
            'can_manage_settings', 'can_view_all_tickets', 'can_close_tickets',
            'can_manage_users', 'can_view_reports', 'can_view_restricted_kb',
            'can_manage_kb', 'can_create_ticket', 'can_edit_ticket',
            'can_delete_ticket', 'can_assign_ticket', 'can_reply_internal',
            'can_reply_customer', 'can_view_device_credentials', 'can_view_org_credentials',
            'can_reset_user_mfa',
            'can_create_workorder', 'can_edit_workorder', 'can_close_workorder',
            'can_view_prospects', 'can_view_estimates', 'can_view_sales',
            'can_process_payments',
        ]
        widgets = {
            'name': forms.TextInput(attrs={'class': _INPUT}),
            'description': forms.TextInput(attrs={'class': _INPUT, 'placeholder': 'Optional description'}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        _cb = {'class': 'h-4 w-4 text-blue-600 border-gray-300 rounded'}
        for fname, field in self.fields.items():
            if isinstance(field.widget, forms.CheckboxInput):
                field.widget.attrs.update(_cb)
        self.fields['description'].required = False
