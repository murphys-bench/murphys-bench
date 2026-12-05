from django.db import models
from django.db.models import Q
from django.contrib.auth.models import AbstractUser
from django.contrib.contenttypes.fields import GenericForeignKey, GenericRelation
from django.contrib.contenttypes.models import ContentType
from django.utils import timezone
from django.core.validators import MinValueValidator, MaxValueValidator
from encrypted_model_fields.fields import EncryptedCharField, EncryptedTextField
from django.conf import settings as django_settings
from django.core.files.storage import FileSystemStorage
import os

from .shop_time import default_time_zone, validate_time_zone


def attachment_upload_path(instance, filename):
    ct = instance.content_type
    return f'attachments/{ct.app_label}/{ct.model}/{instance.object_id}/{filename}'


class PrivateMediaStorage(FileSystemStorage):
    """Filesystem storage rooted at PRIVATE_MEDIA_ROOT, which is deliberately
    OUTSIDE MEDIA_ROOT so nginx's /media/ alias can never serve these files — the
    authenticated, authorization-checked download view is the only way to them.
    Location is resolved dynamically (not cached at import) so tests can point it
    at a temp dir via the settings fixture."""

    @property
    def base_location(self):
        return django_settings.PRIVATE_MEDIA_ROOT

    @property
    def location(self):
        return os.path.abspath(self.base_location)


def private_attachment_storage():
    """Return the private attachment storage. Passed as a callable so Django keeps
    the storage out of migrations."""
    return PrivateMediaStorage()


def _save_with_unique_number(instance, number_field, generator, save_super, attempts=6):
    """Insert `instance`, retrying number assignment if a concurrent insert
    grabbed the same number first.

    Without this, two near-simultaneous creates (e.g. back-to-back inbound
    emails) can both compute the same `max()+1` number and the second insert
    fails on the unique constraint. Each retry regenerates from a fresh read of
    the database, so it picks up the number the winner just committed.
    """
    from django.db import IntegrityError, transaction
    last_error = None
    for _ in range(attempts):
        if not getattr(instance, number_field):
            setattr(instance, number_field, generator())
        try:
            with transaction.atomic():
                return save_super()
        except IntegrityError as exc:
            last_error = exc
            setattr(instance, number_field, '')  # force regeneration next loop
    raise last_error


class Role(models.Model):
    """Permission role assigned to users."""

    name = models.CharField(max_length=100, unique=True)
    description = models.TextField(blank=True)
    is_system = models.BooleanField(
        default=False,
        help_text='System roles cannot be deleted.',
    )

    # Permission flags
    can_manage_settings = models.BooleanField(default=False, help_text='Access admin panel and SiteSettings.')
    can_view_all_tickets = models.BooleanField(default=False, help_text='View all tickets (vs. own only).')
    # ⚠ Default flipped False → True in migration 0102, which also backfilled True
    # onto every existing role. Until v0.12.0 nothing enforced this flag, so every
    # technician could close tickets regardless of what the box said. Enforcing it
    # at the old default would have silently removed that from working shops on
    # upgrade. True is what those shops already had; unchecking it is now the
    # deliberate act. Do not "restore" the False default — that is the upgrade bug.
    can_close_tickets = models.BooleanField(default=True, help_text='Resolve and close tickets.')
    can_manage_users = models.BooleanField(default=False, help_text='Create and manage user accounts.')
    can_view_reports = models.BooleanField(default=False, help_text='Access reporting section (Batch 6).')
    can_view_restricted_kb = models.BooleanField(default=False, help_text='View admin-only KB articles.')
    can_manage_kb = models.BooleanField(default=False, help_text='Create and edit KB articles.')
    can_create_ticket = models.BooleanField(default=True)
    can_edit_ticket = models.BooleanField(default=True)
    can_delete_ticket = models.BooleanField(default=False)
    can_assign_ticket = models.BooleanField(default=True)
    can_reply_internal = models.BooleanField(default=True)
    can_reply_customer = models.BooleanField(default=True)
    can_view_device_credentials = models.BooleanField(default=False, help_text='Reveal encrypted device credentials (username/password).')
    can_view_org_credentials = models.BooleanField(default=False, help_text='Reveal the shared organization credential vault (Wi-Fi, portal logins, vendor accounts).')
    can_reset_user_mfa = models.BooleanField(default=False, help_text='Reset (clear) another user\'s two-factor devices for lost-device recovery.')
    can_create_workorder = models.BooleanField(default=True)
    can_edit_workorder = models.BooleanField(default=True)
    can_close_workorder = models.BooleanField(default=True)
    can_view_prospects = models.BooleanField(default=True, help_text='View and manage sales prospects (leads).')
    can_view_estimates = models.BooleanField(default=True, help_text='View and manage sales estimates (quotes).')
    can_view_sales = models.BooleanField(default=True, help_text='View and manage counter sales.')
    can_process_payments = models.BooleanField(
        default=False,
        help_text='Trigger a charge against a client\'s card on file in Invoice Ninja. Off by default — opt-in only.',
    )

    class Meta:
        db_table = 'roles'
        ordering = ['name']

    def __str__(self):
        return self.name

    def delete(self, *args, **kwargs):
        if self.is_system:
            raise ValueError(f'Cannot delete system role: {self.name}')
        super().delete(*args, **kwargs)


class TechSkill(models.Model):
    """Skills that can be assigned to technicians for future routing."""

    name = models.CharField(max_length=100, unique=True)
    description = models.TextField(blank=True)

    class Meta:
        db_table = 'tech_skills'
        ordering = ['name']

    def __str__(self):
        return self.name


class User(AbstractUser):
    """Extended user model for technicians and admins"""

    ROLE_CHOICES = [
        ('admin', 'Administrator'),
        ('technician', 'Technician'),
        ('viewer', 'Viewer (Read-Only)'),
    ]

    role = models.CharField(max_length=20, choices=ROLE_CHOICES, default='technician')
    role_obj = models.ForeignKey(
        'Role',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='users',
        help_text='Role-based permission set. Replaces the legacy role field.',
    )
    phone = models.CharField(max_length=20, blank=True)
    skills = models.ManyToManyField(TechSkill, blank=True, related_name='users')

    LEVEL_CHOICES = [(1, 'Level 1'), (2, 'Level 2'), (3, 'Level 3')]
    level = models.PositiveSmallIntegerField(
        default=1, choices=LEVEL_CHOICES,
        help_text='Escalation level. Tickets escalate upward; higher levels can take over escalated tickets.',
    )

    class Meta:
        db_table = 'users'
        ordering = ['first_name', 'last_name']

    def __str__(self):
        return f"{self.first_name} {self.last_name}" or self.username

    def has_perm_flag(self, flag):
        """Check a permission flag on the user's role_obj."""
        if self.role_obj:
            return getattr(self.role_obj, flag, False)
        # Fallback: admin role string = all perms
        if self.role == 'admin':
            return True
        return False


class Client(models.Model):
    """Companies/customers requesting service"""

    CLIENT_TYPE_CHOICES = [
        ('residential', 'Residential'),
        ('business', 'Business'),
    ]

    id = models.AutoField(primary_key=True)
    name = models.CharField(max_length=255, unique=True)
    client_type = models.CharField(max_length=20, choices=CLIENT_TYPE_CHOICES, default='residential')
    email = models.EmailField(blank=True)
    phone = models.CharField(max_length=20, blank=True)
    address_line1 = models.CharField(max_length=255, blank=True)
    address_line2 = models.CharField(max_length=255, blank=True)
    address_city = models.CharField(max_length=100, blank=True)
    address_state = models.CharField(max_length=2, blank=True)
    address_zip = models.CharField(max_length=10, blank=True)
    notes = models.TextField(blank=True)
    is_active = models.BooleanField(default=True)
    suppress_emails = models.BooleanField(
        default=False,
        help_text='Suppress all automated outbound emails to this client.',
    )
    is_unsorted = models.BooleanField(
        default=False,
        help_text='System "Unsorted / Unverified" bucket: holds inbound tickets '
                  'from senders not yet matched to a real client, pending triage. '
                  'There should only ever be one.',
    )
    # Invoice Ninja client id, saved after the first push (link once, don't sync).
    # Later pushes use this directly — no re-search, no duplicate IN clients.
    invoice_ninja_id = models.CharField(max_length=64, blank=True, default='')
    # Recurring/managed monthly billing (Lane C) — Client is the group membership;
    # the actual charge each month is a Sale (is_recurring=True), not a separate model.
    is_managed = models.BooleanField(
        default=False, db_index=True,
        help_text='In the recurring monthly billing group — appears on the Monthly Clients list.',
    )
    monthly_amount = models.DecimalField(
        max_digits=10, decimal_places=2, null=True, blank=True,
        validators=[MinValueValidator(0)],
        help_text='Optional. Pre-fills the monthly charge amount. Leave blank to enter it each month.',
    )
    billing_day = models.PositiveSmallIntegerField(
        default=1,
        validators=[MinValueValidator(1), MaxValueValidator(31)],
        help_text='Day of the month this managed client is billed (1–31). Nothing '
                  'is hard-coded to the 1st — set each client to their own day. A day '
                  'past the month end bills on the last day (e.g. 31 → Feb 28/29).',
    )
    # Recurring monthly billing TEMPLATE (Lane C). The Client is the 5th LineItem
    # host (after WorkOrder/Estimate/Sale/EstimateOption) — these are the standing
    # monthly charges (named catalog services or custom lines, each with qty +
    # negotiated price) that the monthly run CLONES into that month's draft Sale.
    # No DB column: GenericRelation is a reverse accessor. A client with no lines
    # falls back to the flat monthly_amount (one generic "Monthly Service" line).
    line_items = GenericRelation('LineItem')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'clients'
        ordering = ['name']
        indexes = [
            models.Index(fields=['name']),
            models.Index(fields=['is_active']),
        ]

    UNSORTED_NAME = 'Unsorted / Unverified'

    def __str__(self):
        return self.name

    @classmethod
    def get_unsorted(cls):
        """The single system bucket for unmatched inbound senders awaiting triage."""
        client = cls.objects.filter(is_unsorted=True).first()
        if client:
            return client
        return cls.objects.create(
            name=cls.UNSORTED_NAME, is_unsorted=True, is_active=True,
        )

    def effective_billing_date(self, year, month):
        """This managed client's billing date for the given month, clamped to the
        month's actual last day so a billing_day past the month end still resolves
        (31 → Feb 28/29, 30 → Feb, etc.). No day is treated specially — it's purely
        this client's own billing_day."""
        import calendar
        from datetime import date
        last_day = calendar.monthrange(year, month)[1]
        return date(year, month, min(self.billing_day, last_day))

    def is_billing_due(self, as_of=None):
        """True once this client's billing day has arrived in as_of's month
        (month-end-clamped). Drives the Monthly Clients worklist's 'due' filter —
        a client billed on the 15th isn't due on the 1st."""
        from django.utils import timezone
        as_of = as_of or timezone.localdate()
        return as_of >= self.effective_billing_date(as_of.year, as_of.month)

    @property
    def recurring_total(self):
        """Sum of the priced recurring template lines — what this client's monthly
        draft will total. Unpriced lines ignored (same vocabulary as the other
        LineItem hosts' line_items_total)."""
        from decimal import Decimal
        total = Decimal('0.00')
        for li in self.line_items.all():
            lt = li.line_total
            if lt is not None:
                total += lt
        return total


class Contact(models.Model):
    """Individual people at client companies"""

    id = models.AutoField(primary_key=True)
    client = models.ForeignKey(Client, on_delete=models.CASCADE, related_name='contacts')
    first_name = models.CharField(max_length=100)
    last_name = models.CharField(max_length=100)
    email = models.EmailField(blank=True)
    phone = models.CharField(max_length=20, blank=True)
    title = models.CharField(max_length=100, blank=True)
    is_primary = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)
    notes = models.TextField(blank=True)
    receives_email = models.BooleanField(
        default=True,
        help_text='Uncheck to suppress automated emails to this contact.',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'contacts'
        ordering = ['client', 'last_name', 'first_name']
        indexes = [
            models.Index(fields=['client', 'is_primary']),
            models.Index(fields=['email']),
            models.Index(fields=['phone']),
        ]

    def __str__(self):
        return f"{self.first_name} {self.last_name} ({self.client.name})"


class ContactPhone(models.Model):
    """Additional phone numbers for a contact (beyond the primary phone field)."""

    PHONE_TYPE_CHOICES = [
        ('cell', 'Cell'),
        ('home', 'Home'),
        ('work', 'Work'),
        ('other', 'Other'),
    ]

    contact = models.ForeignKey(Contact, on_delete=models.CASCADE, related_name='phone_numbers')
    number = models.CharField(max_length=30)
    phone_type = models.CharField(max_length=10, choices=PHONE_TYPE_CHOICES, default='cell')
    label = models.CharField(max_length=50, blank=True, help_text="Optional custom label, e.g. 'Mom's cell'")

    class Meta:
        db_table = 'contact_phones'
        ordering = ['phone_type', 'number']

    def __str__(self):
        return f"{self.number} ({self.get_phone_type_display()})"


class Prospect(models.Model):
    """A prospective customer (sales lead), captured contact-first before they
    become a paying Client. Promoted to a Client (+ a primary Contact) when the
    work is accepted. Thin by design — the financial layer's customer spine."""

    STATUS_CHOICES = [
        ('new', 'New'),
        ('contacted', 'Contacted'),
        ('quoted', 'Quoted'),
        ('won', 'Won'),
        ('lost', 'Lost'),
    ]

    # The contact comes first — a lead is always a person we're talking to,
    # who may or may not sit within a company.
    contact_first_name = models.CharField(max_length=100)
    contact_last_name = models.CharField(max_length=100, blank=True)
    company = models.CharField(
        max_length=255, blank=True,
        help_text='The company this contact belongs to, if any (required for business).',
    )
    # Known up front, before any quote — drives the company-vs-individual shape.
    client_type = models.CharField(
        max_length=20, choices=Client.CLIENT_TYPE_CHOICES, default='residential',
    )
    email = models.EmailField(blank=True)
    phone = models.CharField(max_length=20, blank=True)
    notes = models.TextField(blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='new')

    # Set when promoted; links the lead to the Client it became.
    promoted_to = models.ForeignKey(
        Client, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='promoted_from_prospects',
    )
    promoted_at = models.DateTimeField(null=True, blank=True)

    created_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='prospects_created',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'prospects'
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['status']),
            models.Index(fields=['email']),
        ]

    def __str__(self):
        return self.display_name

    @property
    def contact_name(self):
        return f"{self.contact_first_name} {self.contact_last_name}".strip()

    @property
    def display_name(self):
        """Company — Contact for business; the contact's name for residential."""
        if self.company:
            name = self.contact_name
            return f"{self.company} — {name}" if name else self.company
        return self.contact_name

    @property
    def name(self):
        """What a Client calls its name. Lets a prospect stand in for a client
        wherever a template or greeting reads {{ client.name }}."""
        return self.display_name

    @property
    def is_promoted(self):
        return self.promoted_to_id is not None

    def promote_to_client(self):
        """Create a Client (+ a primary Contact) from this lead and link it back.

        Business → Client named for the company; residential → Client named for
        the person. A Contact is always created (contact-first). Idempotent: a
        prospect that's already been promoted returns its existing Client."""
        from django.db import transaction
        from django.utils import timezone

        if self.promoted_to_id:
            return self.promoted_to

        with transaction.atomic():
            if self.client_type == 'business' and self.company:
                client_name = self.company
            else:
                client_name = self.contact_name or self.company or 'Unnamed'

            client = Client.objects.create(
                name=client_name,
                client_type=self.client_type,
                email=self.email,
                phone=self.phone,
                notes=self.notes,
            )
            Contact.objects.create(
                client=client,
                first_name=self.contact_first_name,
                last_name=self.contact_last_name or '',
                email=self.email,
                phone=self.phone,
                is_primary=True,
            )
            self.promoted_to = client
            self.promoted_at = timezone.now()
            self.status = 'won'
            self.save(update_fields=['promoted_to', 'promoted_at', 'status', 'updated_at'])
        return client


class RepairTypeCategory(models.Model):
    """Grouping for repair types, e.g. Hardware, Software, Networking."""

    name = models.CharField(max_length=100, unique=True)
    sort_order = models.PositiveIntegerField(default=0)

    class Meta:
        db_table = 'repair_type_categories'
        ordering = ['sort_order', 'name']

    def __str__(self):
        return self.name


class RepairType(models.Model):
    """Categories of repairs (e.g., Laptop Repair, Desktop Repair)"""

    id = models.AutoField(primary_key=True)
    category = models.ForeignKey(
        RepairTypeCategory, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='repair_types'
    )
    name = models.CharField(max_length=100, unique=True)
    description = models.TextField(blank=True)
    sort_order = models.PositiveIntegerField(default=0)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'repair_types'
        ordering = ['category__sort_order', 'sort_order', 'name']
        indexes = [
            models.Index(fields=['is_active']),
        ]

    def __str__(self):
        return self.name


class DeviceType(models.Model):
    """An operator-editable device type (Settings → Device Types).

    Replaces the old hardcoded DEVICE_TYPE_CHOICES (and the hand-copied duplicate
    of it that lived in views.py for the checklist-items tab — the drift those
    two copies invited is why this is a table). Mike's ruling, Aug 15 2026: he can
    freely add, subtract, or modify device types. Devices and checklist scoping
    reference types by slug, so renaming a LABEL is always safe; deleting a type
    is refused while devices or checklist items still use its slug."""

    slug = models.SlugField(max_length=50, unique=True)
    label = models.CharField(max_length=100)
    icon = models.CharField(
        max_length=50, default='question',
        help_text="Icon name from the built-in set (e.g. laptop, desktop, wifi).",
    )
    sort_order = models.IntegerField(default=0)

    class Meta:
        db_table = 'device_types'
        ordering = ['sort_order', 'label']

    def __str__(self):
        return self.label

    @classmethod
    def labels_by_slug(cls):
        return dict(cls.objects.values_list('slug', 'label'))

    def usage(self):
        """(device_count, checklist_count) referencing this slug."""
        device_count = Device.objects.filter(device_type=self.slug).count()
        checklist_count = sum(
            1 for item in ChecklistItem.objects.all()
            if self.slug in (item.device_types or []))
        return device_count, checklist_count

    def delete(self, *args, **kwargs):
        # Refused at the model, not only in the Settings view, so Django admin
        # and the shell cannot orphan devices or silently un-scope checklist
        # items.
        device_count, checklist_count = self.usage()
        if device_count or checklist_count:
            raise models.ProtectedError(
                f'Device type "{self.label}" is still used by {device_count} device(s) '
                f'and {checklist_count} checklist item(s).', [])
        return super().delete(*args, **kwargs)


class Device(models.Model):
    """Equipment being serviced"""

    # Retired as the source of truth (DeviceType rows are, seeded by mig 0106);
    # kept only as the legacy fallback for labels and as seed data.
    DEVICE_TYPE_CHOICES = [
        ('laptop', 'Laptop'),
        ('desktop', 'Desktop'),
        ('server', 'Server'),
        ('mobile', 'Mobile Phone'),
        ('tablet', 'Tablet'),
        ('printer', 'Printer'),
        ('other', 'Other'),
    ]

    OS_CHOICES = [
        ('windows', 'Windows'),
        ('macos', 'macOS'),
        ('linux', 'Linux'),
        ('ios', 'iOS'),
        ('android', 'Android'),
        ('chromeos', 'ChromeOS'),
        ('other', 'Other'),
    ]

    CONDITION_CHOICES = [
        ('used', 'Used'),
        ('new', 'New'),
        ('damaged', 'Damaged'),
    ]

    id = models.AutoField(primary_key=True)
    # Nullable so a walk-in/anonymous repair's device is a real, permanent
    # Device row (full manufacturer/model/type/repair history) rather than
    # forcing it onto a shared placeholder Client that would accumulate every
    # one-off repair forever. Device-level trend reporting (failure rates by
    # make/model/type) never needed to go through Client anyway.
    client = models.ForeignKey(Client, on_delete=models.SET_NULL, null=True, blank=True, related_name='devices')
    repair_type = models.ForeignKey(RepairType, on_delete=models.SET_NULL, null=True, related_name='devices')
    assigned_contact = models.ForeignKey('Contact', on_delete=models.SET_NULL, null=True, blank=True, related_name='devices')
    name = models.CharField(max_length=255, help_text="e.g., 'Mike\'s Laptop'")
    # Slug of a DeviceType row; validated in forms (choices deliberately not
    # baked in, so operator-added types work without a code change).
    device_type = models.CharField(max_length=50, default='laptop')
    serial_number = models.CharField(max_length=100, blank=True, null=True, unique=True)
    model = models.CharField(max_length=100, blank=True)
    manufacturer = models.CharField(max_length=100, blank=True)
    os = models.CharField(max_length=20, choices=OS_CHOICES, blank=True)
    os_version = models.CharField(max_length=100, blank=True)
    # Hardware specs — free text; values vary too widely to constrain
    cpu = models.CharField(max_length=150, blank=True, help_text="Processor, e.g. 'Intel Core i7-1185G7' or 'Apple M2'")
    ram = models.CharField(max_length=100, blank=True, help_text="Physical memory, e.g. '16 GB'")
    storage = models.CharField(max_length=150, blank=True, help_text="Disk, e.g. '512 GB SSD' or '1 TB NVMe + 2 TB HDD'")
    condition_at_intake = models.CharField(max_length=20, choices=CONDITION_CHOICES, blank=True)
    notes = models.TextField(blank=True)
    # Encrypted device credentials — stored AES-256, revealed via HTMX eye icon
    device_username = EncryptedCharField(max_length=255, blank=True)
    device_password = EncryptedCharField(max_length=255, blank=True)
    credential_notes = EncryptedTextField(blank=True)
    is_active = models.BooleanField(default=True)
    # "Covered by" — which recurring Contract this machine falls under, if any.
    # One machine = one Device record (Mike's Aug 15 2026 ruling; mig 0107 merged
    # the old Asset model back in). Being covered carries no billing of its own:
    # recurring charges live on the Contract's lines, one-off work bills through
    # the work order or sale.
    contract = models.ForeignKey('Contract', on_delete=models.SET_NULL, null=True, blank=True, related_name='devices')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'devices'
        ordering = ['client', 'name']
        indexes = [
            models.Index(fields=['client', 'is_active']),
            models.Index(fields=['device_type']),
            models.Index(fields=['serial_number']),
        ]

    def __str__(self):
        owner = self.client.name if self.client_id else 'Walk-in'
        return f"{self.name} ({owner})"

    def save(self, *args, **kwargs):
        # Store blank serials as NULL so the unique constraint permits many
        # serial-less devices (NULLs are distinct; empty strings are not).
        if not self.serial_number:
            self.serial_number = None
        # Coverage invariant, enforced at the model so no path (form, admin,
        # shell) can attach another client's contract: a device is covered
        # only by a contract belonging to its own client.
        if self.contract_id is not None:
            owner_id = Contract.objects.filter(pk=self.contract_id).values_list('client_id', flat=True).first()
            if owner_id is None or owner_id != self.client_id:
                raise ValueError('A device can only be covered by a contract belonging to its own client.')
        if self.assigned_contact_id is not None:
            owner_id = Contact.objects.filter(pk=self.assigned_contact_id).values_list('client_id', flat=True).first()
            if owner_id is None or owner_id != self.client_id:
                raise ValueError("A device's assigned contact must belong to the device's own client.")
        super().save(*args, **kwargs)

    @property
    def type_label(self):
        """Display label for device_type, looked up from DeviceType rows (with the
        legacy hardcoded list as fallback for a slug that lost its row)."""
        labels = DeviceType.labels_by_slug()
        return labels.get(self.device_type) or dict(self.DEVICE_TYPE_CHOICES).get(
            self.device_type, self.device_type)


class SLAPlan(models.Model):
    """Service Level Agreement — defines response/resolution deadline."""

    name = models.CharField(max_length=100, unique=True)
    grace_period_hours = models.PositiveIntegerField(
        default=24,
        help_text='Hours from ticket creation until overdue.',
    )
    is_active = models.BooleanField(default=True)
    is_transient = models.BooleanField(
        default=False,
        help_text='Transient SLAs apply to short-lived tickets (e.g. same-day callbacks).',
    )
    disable_overdue_alerts = models.BooleanField(
        default=False,
        help_text='Suppress overdue badges for tickets on this plan.',
    )

    class Meta:
        db_table = 'sla_plans'
        ordering = ['name']

    def __str__(self):
        return f'{self.name} ({self.grace_period_hours}h)'


class HelpTopic(models.Model):
    """Ticket classification topic with optional default SLA."""

    name = models.CharField(max_length=100, unique=True)
    description = models.TextField(blank=True)
    default_sla = models.ForeignKey(
        SLAPlan,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='help_topics',
    )
    is_active = models.BooleanField(default=True)
    sort_order = models.IntegerField(default=0)

    class Meta:
        db_table = 'help_topics'
        ordering = ['sort_order', 'name']

    def __str__(self):
        return self.name


class Ticket(models.Model):
    """Initial service request (starts workflow)"""

    SOURCE_CHOICES = [
        ('email', 'Email'),
        ('phone', 'Phone'),
        ('web', 'Web Form'),
        ('rmm', 'RMM System'),
        ('system', 'System Alert'),
    ]

    STATUS_CHOICES = [
        ('new', 'New'),
        ('open', 'Open'),
        ('in_progress', 'In Progress'),
        ('waiting_on_customer', 'Waiting on Customer'),
        ('resolved', 'Resolved'),
        ('closed', 'Closed'),
        ('converted', 'Converted to Work Order'),
    ]

    # Same four levels as WorkOrder. Priority is set at intake (the requester or
    # the source declares how badly it hurts: T2 selections, an RMM severity, or
    # the New Ticket form) and adjusted internally as the tech works it. It is an
    # INTERNAL fact: it never emails the client and never moves the SLA clock.
    # (Ruled Aug 18 2026; see mb-docs MANAGED-LANE-PASS.md, Station 3.)
    PRIORITY_CHOICES = [
        ('low', 'Low'),
        ('normal', 'Normal'),
        ('high', 'High'),
        ('urgent', 'Urgent'),
    ]

    id = models.AutoField(primary_key=True)
    ticket_number = models.CharField(max_length=20, unique=True, db_index=True)
    client = models.ForeignKey(Client, on_delete=models.CASCADE, related_name='tickets')
    device = models.ForeignKey(Device, on_delete=models.SET_NULL, null=True, blank=True, related_name='tickets')
    help_topic = models.ForeignKey(
        'HelpTopic',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='tickets',
    )
    sla_plan = models.ForeignKey(
        'SLAPlan',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='tickets',
    )
    due_at = models.DateTimeField(null=True, blank=True, help_text='Calculated from SLA grace period on assignment.')
    overdue_acknowledged_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='overdue_acknowledgments',
    )
    overdue_acknowledged_at = models.DateTimeField(null=True, blank=True)
    first_responded_at = models.DateTimeField(
        null=True, blank=True, db_index=True,
        help_text='Set on the first staff customer-visible reply. Once set, the response '
                  'SLA is met and the ticket can no longer go overdue.',
    )
    subject = models.CharField(max_length=255)
    description = models.TextField()
    source = models.CharField(max_length=20, choices=SOURCE_CHOICES, default='email')
    priority = models.CharField(max_length=20, choices=PRIORITY_CHOICES, default='normal')
    status = models.CharField(max_length=50, default='open', db_index=True)
    closed_at = models.DateTimeField(
        null=True, blank=True,
        help_text='Stamped when the ticket enters resolved/closed; cleared when it '
                  'leaves those statuses. Gates the reply reopen window (Slice 4) — '
                  'deliberately NOT stamped for "converted" (the work order is the '
                  'active record there, not the ticket).',
    )
    contact = models.ForeignKey(
        'Contact',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='tickets',
    )
    assigned_to = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='tickets_assigned',
    )
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='tickets_created')
    needs_response = models.BooleanField(default=False, db_index=True)
    wo_complete = models.BooleanField(default=False, db_index=True)
    escalation_level = models.PositiveSmallIntegerField(
        default=1, db_index=True,
        help_text='Level required to take this ticket. Raised by Escalate; the current '
                  'owner keeps it until a higher-level tech claims it.',
    )
    assignment_unseen = models.BooleanField(
        default=False, db_index=True,
        help_text='True when transferred/assigned to a user by someone else, until that '
                  'user first opens the ticket. Drives the "new to you" indicator.',
    )
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'tickets'
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['client', 'status']),
            models.Index(fields=['assigned_to', 'status']),
            models.Index(fields=['source']),
        ]

    def __str__(self):
        return f"{self.ticket_number}: {self.subject}"

    def save(self, *args, **kwargs):
        if self._state.adding:
            if not self.sla_plan_id and self.client_id:
                self.assign_default_sla_for_client()
            return _save_with_unique_number(
                self, 'ticket_number', self.generate_ticket_number,
                lambda: super(Ticket, self).save(*args, **kwargs),
            )
        return super().save(*args, **kwargs)

    def assign_default_sla_for_client(self):
        """Stamp sla_plan/due_at from the client-type default (SiteSettings).

        Driven solely by Client.client_type — help topic has no say. No-op if
        the matching default isn't configured (tickets stay clock-less, same
        as today, until an admin sets one).
        """
        # MB's own alerts are not customer work and have no response SLA. The
        # "System Alerts" client is created with the model default client_type,
        # 'residential', so on any shop that had set a residential default every
        # failed backup got a 24-hour response clock, turned red when nobody
        # "answered" it, and counted as a miss in the SLA compliance report. Our
        # monitoring degraded the metric it exists to protect.
        if self.source == 'system':
            return
        site = SiteSettings.get()
        plan = (
            site.default_business_sla if self.client.client_type == 'business'
            else site.default_residential_sla
        )
        if plan:
            self.due_at = (self.created_at or timezone.now()) + timezone.timedelta(
                hours=plan.grace_period_hours
            )
            self.sla_plan = plan
            self.overdue_acknowledged_by = None
            self.overdue_acknowledged_at = None

    # Statuses that stamp/clear closed_at. Deliberately excludes 'converted' —
    # the work order is the active record there, not the ticket (see closed_at
    # help_text). Kept as its own tuple rather than importing views.TICKET_CLOSED_STATUSES
    # to avoid a models->views dependency; the two are intentionally kept in sync.
    CLOSED_AT_STATUSES = ('resolved', 'closed')

    def apply_status_change(self, new_status):
        """Set status, stamping/clearing closed_at accordingly. Caller still
        saves. Entering resolved/closed for the first time stamps closed_at;
        leaving them clears it; resolved<->closed (still "done") doesn't
        re-stamp — closed_at means 'when did this stop being active', not
        'which done-flavor is it currently in'."""
        old_status = self.status
        if new_status in self.CLOSED_AT_STATUSES and old_status not in self.CLOSED_AT_STATUSES:
            self.closed_at = timezone.now()
        elif new_status not in self.CLOSED_AT_STATUSES:
            self.closed_at = None
        self.status = new_status

    # --- Reopen window: ONE rule, used by the inbound reply path AND auto-close ---
    # Inside the window a late client reply threads in and flags the done ticket;
    # once it has run out, auto-close marks Resolved tickets Closed and a reply
    # starts a new linked ticket instead. The two paths must agree at the exact
    # boundary, so both go through these helpers. A ticket with no closed_at
    # (history from before the stamp existed) is treated as inside forever.

    @staticmethod
    def reopen_window_cutoff(now=None, window_days=None):
        """Instant before which a done ticket is OUT of the reopen window."""
        from datetime import timedelta
        now = now or timezone.now()
        if window_days is None:
            window_days = SiteSettings.get().ticket_reopen_window_days
        return now - timedelta(days=window_days)

    def within_reopen_window(self, now=None, window_days=None):
        if self.closed_at is None:
            return True
        return self.closed_at > self.reopen_window_cutoff(now, window_days)

    @classmethod
    def past_reopen_window(cls, now=None, window_days=None):
        """Resolved tickets whose reopen window has run out: the auto-close set.
        Mirrors within_reopen_window exactly (closed_at <= cutoff is out)."""
        return cls.objects.filter(
            status='resolved', closed_at__lte=cls.reopen_window_cutoff(now, window_days),
        )

    @classmethod
    def generate_ticket_number(cls):
        """Generate sequential ticket number like TKT-00001"""
        import re
        existing = cls.objects.filter(
            ticket_number__regex=r'^TKT-\d{5}$'
        ).values_list('ticket_number', flat=True)
        nums = [int(n[4:]) for n in existing if re.match(r'^TKT-\d{5}$', n)]
        next_num = (max(nums) + 1) if nums else 1
        return f"TKT-{next_num:05d}"

    attachments = GenericRelation('Attachment')

    CLOSED_STATUSES = {'resolved', 'closed', 'converted'}

    @property
    def time_spent_minutes(self):
        """Total logged minutes across all TicketWorkLog entries."""
        return self.work_logs.aggregate(total=models.Sum('minutes'))['total'] or 0

    @property
    def time_spent_display(self):
        m = self.time_spent_minutes
        if m == 0:
            return '—'
        h, rem = divmod(m, 60)
        if h and rem:
            return f'{h}h {rem}m'
        elif h:
            return f'{h}h'
        return f'{rem}m'

    @property
    def is_overdue(self):
        if not self.due_at:
            return False
        if self.first_responded_at:
            # The only SLA is a response deadline; the first staff reply meets it
            # permanently. The clock never re-arms after that.
            return False
        if self.status in self.CLOSED_STATUSES:
            return False
        if self.sla_plan and self.sla_plan.disable_overdue_alerts:
            return False
        return timezone.now() > self.due_at

    @classmethod
    def overdue_queryset(cls, qs=None):
        """Tickets that are currently overdue — the DB-level mirror of ``is_overdue``.

        Single source of truth for every count/filter (dashboard tile, ticket list
        ?overdue, queue criteria, SLA command) so they can't drift from the property.
        A ticket is overdue when it has a deadline that has passed, no staff reply has
        gone out yet, it isn't closed/resolved/converted, and its SLA isn't muted.
        """
        if qs is None:
            qs = cls.objects.all()
        return qs.filter(
            due_at__isnull=False,
            due_at__lt=timezone.now(),
            first_responded_at__isnull=True,
        ).exclude(
            status__in=cls.CLOSED_STATUSES,
        ).exclude(
            sla_plan__disable_overdue_alerts=True,
        )

    @property
    def overdue_is_acknowledged(self):
        """True if the current overdue period has been acknowledged."""
        return self.is_overdue and self.overdue_acknowledged_at is not None

    def assign_sla(self, sla_plan):
        """Assign an SLA plan and calculate due_at. Clears any prior acknowledgment."""
        self.sla_plan = sla_plan
        if sla_plan:
            self.due_at = self.created_at + timezone.timedelta(hours=sla_plan.grace_period_hours)
        else:
            self.due_at = None
        self.overdue_acknowledged_by = None
        self.overdue_acknowledged_at = None

    def get_linked_tickets(self):
        """Return all tickets linked to this one, regardless of link direction"""
        links_a = self.links_as_a.select_related('ticket_b', 'created_by').all()
        links_b = self.links_as_b.select_related('ticket_a', 'created_by').all()
        results = []
        for link in links_a:
            results.append({'ticket': link.ticket_b, 'link_type': link.link_type, 'link_id': link.pk})
        for link in links_b:
            results.append({'ticket': link.ticket_a, 'link_type': link.link_type, 'link_id': link.pk})
        return results

    MAX_LEVEL = 3

    def _holder_level(self):
        """The level the ticket effectively sits at right now — its owner's level,
        or its current escalation level if unassigned."""
        if self.assigned_to_id:
            return self.assigned_to.level or 1
        return self.escalation_level

    @property
    def can_escalate(self):
        """False once the ticket is already at (or above) the top level for whoever
        currently holds it — there's nowhere higher to send it."""
        return max(self.escalation_level, self._holder_level()) < self.MAX_LEVEL

    def escalate(self):
        """Raise the ticket to one level above whoever currently holds it (capped).
        The current owner keeps it until a higher-level tech claims it, so the client
        is never left without a person. Returns False if already at the top."""
        target = min(self.MAX_LEVEL, max(self.escalation_level, self._holder_level()) + 1)
        if target > self.escalation_level:
            self.escalation_level = target
            self.save(update_fields=['escalation_level', 'updated_at'])
            return True
        return False

    @property
    def escalation_pending(self):
        """True when the ticket has been escalated above its current owner's level —
        i.e. it's owned, but waiting for someone higher to take over."""
        if self.assigned_to_id is None:
            return False
        return self.escalation_level > (self.assigned_to.level or 1)


class TicketReply(models.Model):
    """Threaded conversation on a ticket (replies, updates, status changes)"""

    REPLY_TYPE_CHOICES = [
        ('customer_visible', 'Customer Visible'),
        ('internal', 'Internal Only'),
    ]

    id = models.AutoField(primary_key=True)
    ticket = models.ForeignKey(Ticket, on_delete=models.CASCADE, related_name='replies')
    reply_type = models.CharField(max_length=20, choices=REPLY_TYPE_CHOICES, default='customer_visible', db_index=True)
    content = models.TextField()
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='ticket_replies')
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'ticket_replies'
        ordering = ['created_at']
        indexes = [
            models.Index(fields=['ticket', 'reply_type']),
        ]

    attachments = GenericRelation('Attachment')

    def __str__(self):
        return f"Reply on {self.ticket} by {self.created_by}"


class TicketWorkLog(models.Model):
    """A logged block of time spent on a ticket — lightweight, non-billable.

    Deliberately separate from WorkOrder/LineItem: this captures work that never
    becomes an invoice (a quick account unlock, checking an alert and resolving it)
    so the time still shows up somewhere reportable. Per-entry rows (not a running
    counter) so notes and richer reporting can grow on top of it.
    """

    id = models.AutoField(primary_key=True)
    ticket = models.ForeignKey(Ticket, on_delete=models.CASCADE, related_name='work_logs')
    minutes = models.PositiveIntegerField(validators=[MinValueValidator(1)])
    note = models.CharField(max_length=255, blank=True)
    logged_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='ticket_work_logs')
    logged_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        db_table = 'ticket_work_logs'
        ordering = ['-logged_at']
        indexes = [
            models.Index(fields=['ticket', 'logged_at']),
        ]

    def __str__(self):
        return f"{self.minutes} min on {self.ticket} by {self.logged_by}"


class WorkOrder(models.Model):
    """Repair job (main entity)"""

    # ⚠ There is no 'closed' work order. A work order finishes as 'completed'
    # (or 'cancelled' if it never happened) — Mike's decision, and the reason
    # mark_completed() is the only terminal helper on this model. 'closed' used
    # to sit between the two and belonged to neither: the Register settled it,
    # Reports counted it as finished, the list tabs treated it as active, and a
    # linked ticket was never told the work was done. It was already switched off
    # in Settings → Statuses, so the dropdown had stopped offering it, but the
    # views still accepted it from a posted form — which is how it survived long
    # enough to become a permission bypass. Removed in migration 0104; any work
    # order still holding it was moved to 'completed'.
    #
    # Tickets are unaffected and DO close. Ticket.STATUS_CHOICES keeps its own
    # 'closed', and the migration is scoped to entity_type='workorder'.
    STATUS_CHOICES = [
        ('new', 'New'),
        ('assigned', 'Assigned'),
        ('in_progress', 'In Progress'),
        ('completed', 'Completed'),
        ('cancelled', 'Cancelled'),
    ]

    # Finished work that deserves client follow-up. A cancelled job never gets
    # a thank-you. Read by the one-click send button AND its POST handler —
    # the gate must be the same in both places.
    FOLLOW_UP_STATUSES = ('completed',)

    PRIORITY_CHOICES = [
        ('low', 'Low'),
        ('normal', 'Normal'),
        ('high', 'High'),
        ('urgent', 'Urgent'),
    ]

    SERVICE_TYPE_CHOICES = [
        ('in_shop', 'In-Shop'),
        ('onsite', 'Onsite'),
        ('remote', 'Remote'),
    ]

    id = models.AutoField(primary_key=True)
    work_order_number = models.CharField(max_length=20, unique=True, db_index=True)
    ticket = models.OneToOneField(Ticket, on_delete=models.SET_NULL, null=True, blank=True, related_name='work_order_created')
    # Nullable — a walk-in/anonymous WO has no Client row at all, mirroring Sale
    # (never a shared placeholder that would accumulate every one-off repair).
    client = models.ForeignKey(Client, on_delete=models.SET_NULL, null=True, blank=True, related_name='work_orders')
    device = models.ForeignKey(Device, on_delete=models.SET_NULL, null=True, blank=True, related_name='work_orders')
    contact = models.ForeignKey('Contact', on_delete=models.SET_NULL, null=True, blank=True, related_name='work_orders')
    repair_type = models.ForeignKey(RepairType, on_delete=models.SET_NULL, null=True, related_name='work_orders')
    # Free-text presenting problem + any ad-hoc work the client requested. Not every
    # job fits a predefined repair_type; the bench can edit/add to this freeform. Carried
    # from the ticket's description on conversion. Shown on the printed/emailed repair report.
    reported_problem = models.TextField(blank=True, help_text="Client's reported issue and any work requested; shown on the repair report")
    assigned_to = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='work_orders_assigned')
    service_type = models.CharField(max_length=20, choices=SERVICE_TYPE_CHOICES, default='in_shop')
    status = models.CharField(max_length=50, default='new', db_index=True)
    priority = models.CharField(max_length=20, choices=PRIORITY_CHOICES, default='normal')
    time_spent_minutes = models.IntegerField(default=0, validators=[MinValueValidator(0)])
    scheduled_date = models.DateField(null=True, blank=True)
    completed_date = models.DateTimeField(null=True, blank=True)
    # Hardware specs — snapshotted from the device at WO creation so the WO/report
    # reflects the machine as serviced; edits here sync back to the device master.
    cpu = models.CharField(max_length=150, blank=True, help_text="Processor as serviced")
    ram = models.CharField(max_length=100, blank=True, help_text="Physical memory as serviced")
    storage = models.CharField(max_length=150, blank=True, help_text="Disk as serviced")
    notes_internal = models.TextField(blank=True, help_text="Technician-only notes")
    notes_customer_visible = models.TextField(blank=True, help_text="What the customer sees")
    invoice_ninja_ref = models.CharField(max_length=100, blank=True, help_text='Invoice Ninja invoice number (editable — record where the work actually landed if a draft was merged in IN)')
    # IN invoice id returned by the push — the duplicate-guard key. Set = pushed.
    invoice_ninja_id = models.CharField(max_length=64, blank=True, default='')
    # NOTE: device credentials used to live here as well as on Device. That split meant the
    # WO card and the device page read different stores and could never agree. Retired in
    # mig 0099 — the Device is the single source of truth. See plan
    # ~/.claude/plans/device-credentials-single-store.md
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'work_orders'
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['client', 'status']),
            models.Index(fields=['assigned_to', 'status']),
            models.Index(fields=['status']),
        ]

    attachments = GenericRelation('Attachment')
    line_items = GenericRelation('LineItem')

    def __str__(self):
        owner = self.client.name if self.client_id else 'Walk-in'
        return f"{self.work_order_number}: {owner}"

    @property
    def line_items_total(self):
        """Sum of priced line items on this work order. Unpriced lines (no
        unit_price set) are ignored. MB captures/totals prices only — Invoice
        Ninja remains the billing authority."""
        from decimal import Decimal
        total = Decimal('0.00')
        for li in self.line_items.all():
            lt = li.line_total
            if lt is not None:
                total += lt
        return total

    SPEC_FIELDS = ('cpu', 'ram', 'storage')

    def apply_device_specs(self, force=False):
        """Copy hardware specs from the linked device onto this WO.
        Fills blank targets only, unless force=True (used when the device is (re)assigned)."""
        if not self.device_id:
            return
        device = self.device
        for f in self.SPEC_FIELDS:
            if force or not getattr(self, f):
                setattr(self, f, getattr(device, f, '') or '')

    def sync_specs_to_device(self):
        """Write this WO's hardware specs back to the device master so it stays current.
        Only non-blank values overwrite; returns the list of fields changed on the device."""
        if not self.device_id:
            return []
        device = self.device
        changed = []
        for f in self.SPEC_FIELDS:
            val = getattr(self, f)
            if val and getattr(device, f) != val:
                setattr(device, f, val)
                changed.append(f)
        if changed:
            device.save(update_fields=changed + ['updated_at'])
        return changed

    def save(self, *args, **kwargs):
        if self._state.adding:
            # Snapshot the device's hardware specs onto the WO at creation
            self.apply_device_specs()
            return _save_with_unique_number(
                self, 'work_order_number', self.generate_work_order_number,
                lambda: super(WorkOrder, self).save(*args, **kwargs),
            )
        return super().save(*args, **kwargs)

    @classmethod
    def generate_work_order_number(cls, from_ticket_number=None):
        """Generate sequential WO number like WO-00001.
        If from_ticket_number is given (e.g. TKT-00042), reuse that sequence: WO-00042."""
        if from_ticket_number:
            seq = from_ticket_number.split('-', 1)[-1]
            candidate = f"WO-{seq}"
            if not cls.objects.filter(work_order_number=candidate).exists():
                return candidate
        # Find the highest existing sequential number and increment
        import re
        existing = cls.objects.filter(
            work_order_number__regex=r'^WO-\d{5}$'
        ).values_list('work_order_number', flat=True)
        nums = [int(n[3:]) for n in existing if re.match(r'^WO-\d{5}$', n)]
        next_num = (max(nums) + 1) if nums else 1
        return f"WO-{next_num:05d}"

    @property
    def time_spent_display(self):
        m = self.time_spent_minutes or 0
        if m == 0:
            return '—'
        h, rem = divmod(m, 60)
        if h and rem:
            return f'{h}h {rem}m'
        elif h:
            return f'{h}h'
        return f'{rem}m'

    def mark_completed(self):
        """Mark work order as completed with timestamp"""
        self.status = 'completed'
        self.completed_date = timezone.now()
        self.save()


class WorkOrderNote(models.Model):
    """Comments/updates on a work order"""

    NOTE_TYPE_CHOICES = [
        ('customer_visible', 'Customer Visible'),
        ('internal', 'Internal Only'),
    ]

    id = models.AutoField(primary_key=True)
    work_order = models.ForeignKey(WorkOrder, on_delete=models.CASCADE, related_name='notes')
    note_type = models.CharField(max_length=20, choices=NOTE_TYPE_CHOICES, db_index=True)
    content = models.TextField()
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='work_order_notes')
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'work_order_notes'
        ordering = ['created_at']
        indexes = [
            models.Index(fields=['work_order', 'note_type']),
        ]

    attachments = GenericRelation('Attachment')

    def __str__(self):
        return f"Note on {self.work_order} ({self.note_type})"


class WorkOrderItem(models.Model):
    """Line items on a work order (checklist, parts, time entries)"""

    ITEM_TYPE_CHOICES = [
        ('checklist', 'Checklist Item'),
        ('part', 'Part/Material'),
        ('time', 'Time Entry'),
        ('other', 'Other'),
    ]

    id = models.AutoField(primary_key=True)
    work_order = models.ForeignKey(WorkOrder, on_delete=models.CASCADE, related_name='items')
    item_type = models.CharField(max_length=20, choices=ITEM_TYPE_CHOICES, db_index=True)
    description = models.CharField(max_length=255)
    quantity = models.DecimalField(max_digits=10, decimal_places=2, default=1, validators=[MinValueValidator(0)])
    unit = models.CharField(max_length=20, blank=True, help_text="e.g., 'hours', 'each', 'qty'")
    unit_price = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True, validators=[MinValueValidator(0)])
    is_completed = models.BooleanField(default=False, db_index=True)
    CHECK_CHOICES = [('', '—'), ('pass', 'Pass'), ('fail', 'Fail'), ('na', 'N/A')]
    pre_check = models.CharField(max_length=10, choices=CHECK_CHOICES, blank=True, default='')
    post_check = models.CharField(max_length=10, choices=CHECK_CHOICES, blank=True, default='')
    notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'work_order_items'
        ordering = ['work_order', 'created_at']
        indexes = [
            models.Index(fields=['work_order', 'item_type']),
            models.Index(fields=['is_completed']),
        ]

    def __str__(self):
        return f"{self.item_type}: {self.description}"


class Invoice(models.Model):
    """Billing state tracker for a WorkOrder. Tracks status only — not an accounting module."""

    BILLING_STATUS_CHOICES = [
        ('uninvoiced', 'Uninvoiced'),
        ('invoiced', 'Invoiced'),
        ('paid', 'Paid'),
        ('paid_direct', 'Paid Direct'),
        ('disputed', 'Disputed'),
    ]
    PAYMENT_METHOD_CHOICES = [
        ('cash', 'Cash'),
        ('check', 'Check'),
        ('card', 'Card'),
        ('transfer', 'Transfer'),
        ('other', 'Other'),
        ('no_charge', 'No charge'),
    ]

    work_order = models.OneToOneField(WorkOrder, on_delete=models.CASCADE, related_name='invoice')
    billing_status = models.CharField(max_length=20, choices=BILLING_STATUS_CHOICES, default='uninvoiced', db_index=True)
    amount = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    invoiced_date = models.DateField(null=True, blank=True)
    paid_date = models.DateField(null=True, blank=True)
    payment_method = models.CharField(max_length=20, choices=PAYMENT_METHOD_CHOICES, blank=True)
    reference = models.CharField(max_length=100, blank=True, help_text='Check number, Square confirmation, or other transaction reference — printed on the receipt.')
    paid_at = models.DateTimeField(null=True, blank=True)
    notes = models.TextField(blank=True)
    # Invoice Ninja read-back — recorded, not authoritative
    invoice_ninja_id = models.CharField(max_length=100, blank=True)
    in_status = models.CharField(max_length=50, blank=True)
    in_status_checked_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'invoices'

    def __str__(self):
        return f'Invoice for {self.work_order.work_order_number} — {self.get_billing_status_display()}'


class Estimate(models.Model):
    """A priced quote built for a Prospect or Client, ahead of any Work Order.

    MB owns the quote end-to-end (including the customer document) — Invoice
    Ninja is never touched at quote time, so dead/declined quotes never
    clutter IN. Anchors to exactly one of client/prospect (opportunity-shaped,
    not problem-shaped); a ticket is one optional origin, not the anchor."""

    STATUS_CHOICES = [
        ('draft', 'Draft'),
        ('sent', 'Sent'),
        ('accepted', 'Accepted'),
        ('declined', 'Declined'),
        ('expired', 'Expired'),
    ]

    # Anchor — exactly one of these is set (enforced in clean()).
    client = models.ForeignKey(Client, on_delete=models.SET_NULL, null=True, blank=True, related_name='estimates')
    prospect = models.ForeignKey(Prospect, on_delete=models.SET_NULL, null=True, blank=True, related_name='estimates')

    # Optional context — none of these are required.
    ticket = models.ForeignKey(Ticket, on_delete=models.SET_NULL, null=True, blank=True, related_name='estimates')
    contact = models.ForeignKey(Contact, on_delete=models.SET_NULL, null=True, blank=True, related_name='estimates')
    device = models.ForeignKey(Device, on_delete=models.SET_NULL, null=True, blank=True, related_name='estimates')

    estimate_number = models.CharField(max_length=20, unique=True)
    scope = models.TextField(blank=True, help_text='What we\'re quoting — free text.')
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='draft', db_index=True)
    expires_on = models.DateField(null=True, blank=True)
    # Label for the estimate's own (unscoped) line items — only shown once
    # EstimateOptions exist, so it can be renamed to read like a real option
    # ("Base", "Common Costs", etc.) instead of the generic default.
    general_label = models.CharField(max_length=120, default='General')

    # Decline path (populated in Slice 2c).
    decline_reason = models.TextField(blank=True)

    # Revision chain — a sent/declined estimate freezes; revising creates a new
    # linked estimate (preserves an audit trail of what was offered/declined).
    revision_of = models.ForeignKey(
        'self', on_delete=models.SET_NULL, null=True, blank=True, related_name='revisions',
    )

    # Accept path (populated in Slice 2c).
    accepted_at = models.DateTimeField(null=True, blank=True)
    work_order = models.ForeignKey(WorkOrder, on_delete=models.SET_NULL, null=True, blank=True, related_name='source_estimate')

    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='estimates_created')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    line_items = GenericRelation('LineItem')

    class Meta:
        db_table = 'estimates'
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['status']),
        ]

    def __str__(self):
        return f'{self.estimate_number} — {self.display_name}'

    def clean(self):
        from django.core.exceptions import ValidationError
        if bool(self.client_id) == bool(self.prospect_id):
            raise ValidationError('An estimate must be anchored to exactly one of Client or Prospect.')

    @property
    def display_name(self):
        if self.client_id:
            return self.client.name
        if self.prospect_id:
            return self.prospect.display_name
        return 'Unanchored'

    @property
    def is_locked(self):
        """Read-only once accepted (the WO it spawned is the live record now) or
        once superseded by a revision (the new linked estimate is the live one)."""
        return self.status == 'accepted' or self.revisions.exists()

    @property
    def line_items_total(self):
        """Sum of priced line items. Unpriced lines are ignored — mirrors
        WorkOrder.line_items_total so the same vocabulary applies pre-WO."""
        from decimal import Decimal
        total = Decimal('0.00')
        for li in self.line_items.all():
            lt = li.line_total
            if lt is not None:
                total += lt
        return total

    def save(self, *args, **kwargs):
        if self._state.adding:
            return _save_with_unique_number(
                self, 'estimate_number', self.generate_estimate_number,
                lambda: super(Estimate, self).save(*args, **kwargs),
            )
        return super().save(*args, **kwargs)

    @classmethod
    def generate_estimate_number(cls):
        """Generate sequential estimate number like EST-00001."""
        import re
        existing = cls.objects.filter(
            estimate_number__regex=r'^EST-\d{5}$'
        ).values_list('estimate_number', flat=True)
        nums = [int(n[4:]) for n in existing if re.match(r'^EST-\d{5}$', n)]
        next_num = (max(nums) + 1) if nums else 1
        return f"EST-{next_num:05d}"


class EstimateOption(models.Model):
    """A named, self-contained pricing option on an Estimate — lets a tech quote
    several comparable choices (e.g. budget/standard/premium device replacement)
    on one document instead of three separate estimates. Each option totals its
    own LineItems independently; rejected options stay on record for history
    (Mike's call — nothing is deleted when the client picks one)."""

    estimate = models.ForeignKey(Estimate, on_delete=models.CASCADE, related_name='options')
    label = models.CharField(max_length=120, help_text='e.g. "Budget", "Standard", "Premium".')
    description = models.TextField(blank=True)
    sort_order = models.PositiveIntegerField(default=0)
    is_selected = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    line_items = GenericRelation('LineItem')

    class Meta:
        db_table = 'estimate_options'
        ordering = ['sort_order', 'created_at']

    def __str__(self):
        return f'{self.label} ({self.estimate.estimate_number})'

    @property
    def total(self):
        from decimal import Decimal
        total = Decimal('0.00')
        for li in self.line_items.all():
            lt = li.line_total
            if lt is not None:
                total += lt
        return total

    def select(self):
        """Mark this option selected, clearing any sibling selection."""
        EstimateOption.objects.filter(estimate_id=self.estimate_id).exclude(pk=self.pk).update(is_selected=False)
        self.is_selected = True
        self.save(update_fields=['is_selected'])


class Sale(models.Model):
    """A counter/walk-in sale — Lane B (Counter). Client is optional (nullable):
    a cash walk-in with no client stays MB-only and is never pushed to Invoice
    Ninja (IN needs a client). Reuses the LineItem GenericRelation exactly like
    WorkOrder/Estimate — same edit/delete UI, same vocabulary.

    Payment/checkout fields are defined now but wired up in Slice 3b (checkout +
    Send-to-IN); this slice (3a) only builds the record + line items."""

    STATUS_CHOICES = [
        ('draft', 'Draft'),
        ('completed', 'Completed'),
        ('void', 'Void'),
    ]
    PAYMENT_METHOD_CHOICES = [
        ('cash', 'Cash'),
        ('check', 'Check'),
        ('card', 'Card'),
        ('other', 'Other'),
        ('no_charge', 'No charge'),
    ]

    client = models.ForeignKey(Client, on_delete=models.SET_NULL, null=True, blank=True, related_name='sales')
    # When set, this recurring Sale was generated by a Contract's billing run (the
    # managed-client layer) rather than the legacy Client-level Lane C run. The two
    # runs never cross-pick: Lane C queries add contract__isnull=True.
    contract = models.ForeignKey('Contract', on_delete=models.SET_NULL, null=True, blank=True, related_name='recurring_sales')
    # The contract billing period this draft covers (e.g. '2026-07', '2026-Q3',
    # '2026'), used as the per-period idempotency key so one contract yields one
    # draft per period regardless of cadence. Blank for non-contract sales.
    billing_period = models.CharField(max_length=12, blank=True)

    # Provenance: this Sale MIRRORS an invoice Invoice Ninja generated on its own
    # (Pull from IN). A mirror is read-only toward IN forever: MB reads its status
    # back but never re-sends, charges, or edits it — IN is the money authority for
    # this record. Deleting the mirror just unlinks it; the invoice becomes
    # pullable again.
    pulled_from_in = models.BooleanField(default=False)

    sale_number = models.CharField(max_length=20, unique=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='draft', db_index=True)
    is_recurring = models.BooleanField(
        default=False,
        help_text='This sale is a recurring charge (Lane C or a Contract), not a counter/walk-in sale.',
    )
    notes = models.TextField(blank=True)

    # Checkout / payment record (Slice 3b).
    payment_method = models.CharField(max_length=20, choices=PAYMENT_METHOD_CHOICES, blank=True)
    amount = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    paid_at = models.DateTimeField(null=True, blank=True)
    reference = models.CharField(max_length=100, blank=True, help_text='Check number or card confirmation reference.')

    # Invoice Ninja push (Slice 3b) — mirrors Invoice/Estimate's read-back trio.
    invoice_ninja_id = models.CharField(max_length=100, blank=True)
    invoice_ninja_ref = models.CharField(max_length=100, blank=True, help_text='Invoice Ninja invoice number (for display).')
    in_status = models.CharField(max_length=50, blank=True)
    in_status_checked_at = models.DateTimeField(null=True, blank=True)
    # A paid push whose invoice is in IN but whose payment MB has not seen
    # confirmed. Kept apart from in_status, which Check IN overwrites.
    in_payment_pending = models.BooleanField(default=False)

    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='sales_created')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    line_items = GenericRelation('LineItem')

    class Meta:
        db_table = 'sales'
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['status']),
        ]
        constraints = [
            # One recurring draft per contract per billing period — a DB-level guard
            # behind the app-level idempotency check, so a race (double-clicked Prepare,
            # or a single Prepare against the batch run) can't create duplicate drafts.
            # Conditional on contract set: non-contract sales all share (null, '') and
            # must not collide.
            models.UniqueConstraint(
                fields=['contract', 'billing_period'],
                condition=models.Q(contract__isnull=False),
                name='uniq_contract_billing_period',
            ),
            # One MB sale per IN invoice — a wrong or raced money link (the same
            # external invoice mirrored under two contracts) is refused by the
            # database, not just by view logic. Blank ids (never pushed/pulled)
            # must not collide.
            models.UniqueConstraint(
                fields=['invoice_ninja_id'],
                condition=~models.Q(invoice_ninja_id=''),
                name='uniq_sale_invoice_ninja_id',
            ),
        ]

    def __str__(self):
        return f'{self.sale_number} — {self.display_name}'

    @property
    def display_name(self):
        if self.client_id:
            return self.client.name
        return 'Walk-in'

    @property
    def is_locked(self):
        """Read-only once completed or voided — and always for a pulled mirror,
        whose content belongs to the Invoice Ninja invoice it reflects."""
        return self.status in ('completed', 'void') or self.pulled_from_in

    @property
    def line_items_total(self):
        """Sum of priced line items. Unpriced lines are ignored — same vocabulary
        as WorkOrder.line_items_total / Estimate.line_items_total."""
        from decimal import Decimal
        total = Decimal('0.00')
        for li in self.line_items.all():
            lt = li.line_total
            if lt is not None:
                total += lt
        return total

    def save(self, *args, **kwargs):
        if self._state.adding:
            return _save_with_unique_number(
                self, 'sale_number', self.generate_sale_number,
                lambda: super(Sale, self).save(*args, **kwargs),
            )
        return super().save(*args, **kwargs)

    @classmethod
    def generate_sale_number(cls):
        """Generate sequential sale number like SALE-00001."""
        import re
        existing = cls.objects.filter(
            sale_number__regex=r'^SALE-\d{5}$'
        ).values_list('sale_number', flat=True)
        nums = [int(n[5:]) for n in existing if re.match(r'^SALE-\d{5}$', n)]
        next_num = (max(nums) + 1) if nums else 1
        return f"SALE-{next_num:05d}"


class Contract(models.Model):
    """A recurring service agreement — the thing that MAKES a client a managed client.

    Rule (Mike): there is no managed client without a Contract. A Contract designates
    a record as managed; absent one, the record is a retail customer on the event-driven
    (WorkOrder/Sale → Invoice Ninja) lane, which is untouched by this model. The two
    lanes stay separate.

    Contract is the 6th LineItem host (after WorkOrder/Estimate/Sale/EstimateOption/
    Client) — its recurring charges reuse the exact catalog-picker + custom-line UI.
    Lines are flat/manual for now; asset-count-driven pricing is a later, hooked slice.
    The monthly billing run (later slice) CLONES these lines into a draft Sale/invoice —
    it never auto-charges; the first real recurring auto-charge is gated separately on
    signed authorizations."""

    STATUS_CHOICES = [
        ('draft', 'Draft'),
        ('active', 'Active'),
        ('expired', 'Expired'),
        ('cancelled', 'Cancelled'),
    ]
    CADENCE_CHOICES = [
        ('monthly', 'Monthly'),
        ('quarterly', 'Quarterly'),
        ('annual', 'Annual'),
    ]

    client = models.ForeignKey(Client, on_delete=models.CASCADE, related_name='contracts')
    contract_number = models.CharField(max_length=20, unique=True)
    title = models.CharField(max_length=200, help_text='e.g. "Managed Services — Monthly"')
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='draft', db_index=True)
    billing_cadence = models.CharField(max_length=20, choices=CADENCE_CHOICES, default='monthly')
    billing_day = models.PositiveSmallIntegerField(
        default=1,
        validators=[MinValueValidator(1), MaxValueValidator(31)],
        help_text='Day of the month this contract bills (1–31). A day past the month end '
                  'bills on the last day (31 → Feb 28/29).',
    )
    start_date = models.DateField(null=True, blank=True)
    end_date = models.DateField(null=True, blank=True, help_text='Blank = open-ended.')
    auto_renew = models.BooleanField(default=False)
    renewal_date = models.DateField(null=True, blank=True)
    notes = models.TextField(blank=True)

    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='contracts_created')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    line_items = GenericRelation('LineItem')

    class Meta:
        db_table = 'contracts'
        ordering = ['client', '-created_at']
        indexes = [
            models.Index(fields=['status']),
            models.Index(fields=['client', 'status']),
        ]

    def __str__(self):
        return f'{self.contract_number} — {self.title}'

    @property
    def is_active(self):
        return self.status == 'active'

    @property
    def line_items_total(self):
        """Sum of priced recurring lines — same vocabulary as the other LineItem hosts."""
        from decimal import Decimal
        total = Decimal('0.00')
        for li in self.line_items.all():
            lt = li.line_total
            if lt is not None:
                total += lt
        return total

    def effective_billing_date(self, year, month):
        """This contract's billing date for the given month, month-end-clamped
        (mirrors Client.effective_billing_date)."""
        import calendar
        from datetime import date
        last_day = calendar.monthrange(year, month)[1]
        return date(year, month, min(self.billing_day, last_day))

    def _anchor_month(self):
        """The cadence anchor month (1–12) — the contract's start month, or January
        if no start date is set. Determines which months are billing months for
        quarterly/annual cadences."""
        return self.start_date.month if self.start_date else 1

    def is_billing_month(self, on_date):
        """Whether on_date's month is a billing month for this cadence. Monthly bills
        every month; quarterly every 3rd month from the anchor; annual only the anchor
        month."""
        if self.billing_cadence == 'monthly':
            return True
        anchor = self._anchor_month()
        if self.billing_cadence == 'quarterly':
            return (on_date.month - anchor) % 3 == 0
        return on_date.month == anchor  # annual

    def period_key(self, on_date):
        """Stable idempotency key for the billing period on_date falls in, per cadence:
        '2026-07' (monthly), '2026-Q3' (quarterly), '2026' (annual)."""
        y = on_date.year
        if self.billing_cadence == 'monthly':
            return f"{y}-{on_date.month:02d}"
        if self.billing_cadence == 'quarterly':
            return f"{y}-Q{(on_date.month - 1) // 3 + 1}"
        return f"{y}"

    def period_bounds(self, on_date):
        """First and last calendar day of the billing period on_date falls in —
        the date window an externally generated invoice must land in to belong
        to this period (Pull from IN). ANCHORED like is_billing_month, not
        calendar-aligned: a February-anchored quarterly contract's periods run
        Feb–Apr, May–Jul, …, and a July-anchored annual contract's period runs
        Jul 1 to the following Jun 30 — never the bare calendar quarter/year."""
        import calendar
        from datetime import date
        months = {'monthly': 1, 'quarterly': 3, 'annual': 12}[self.billing_cadence]
        offset = (on_date.month - self._anchor_month()) % months
        start_y, start_m = on_date.year, on_date.month - offset
        if start_m < 1:
            start_m += 12
            start_y -= 1
        end_y, end_m = start_y, start_m + months - 1
        if end_m > 12:
            end_m -= 12
            end_y += 1
        return (date(start_y, start_m, 1),
                date(end_y, end_m, calendar.monthrange(end_y, end_m)[1]))

    def is_billing_due(self, as_of=None):
        """True once this contract is due in as_of's period: the month must be a
        billing month for the cadence AND the billing_day must have arrived
        (month-end-clamped). Only active contracts are ever billed."""
        from django.utils import timezone
        as_of = as_of or timezone.localdate()
        if self.status != 'active':
            return False
        # A contract past its end date stops billing even if nobody has flipped the
        # status to expired yet — end_date is authoritative when set.
        if self.end_date and as_of > self.end_date:
            return False
        if not self.is_billing_month(as_of):
            return False
        return as_of >= self.effective_billing_date(as_of.year, as_of.month)

    def save(self, *args, **kwargs):
        if self._state.adding:
            return _save_with_unique_number(
                self, 'contract_number', self.generate_contract_number,
                lambda: super(Contract, self).save(*args, **kwargs),
            )
        return super().save(*args, **kwargs)

    @classmethod
    def generate_contract_number(cls):
        """Generate sequential contract number like AGR-00001."""
        import re
        existing = cls.objects.filter(
            contract_number__regex=r'^AGR-\d{5}$'
        ).values_list('contract_number', flat=True)
        nums = [int(n[4:]) for n in existing if re.match(r'^AGR-\d{5}$', n)]
        next_num = (max(nums) + 1) if nums else 1
        return f"AGR-{next_num:05d}"


class PaymentChargeAttempt(models.Model):
    """Immutable audit record of every MB-initiated charge-on-file attempt
    (Slice 5d, extended in Slice 6 to cover WorkOrder settlements at the
    Register). One row per attempt, written on both success and failure —
    never updated afterward. `result` reflects whether the trigger call to
    Invoice Ninja succeeded, NOT whether the card was actually charged: IN's
    auto_bill action queues an async job, so payment truth only comes from
    the follow-up check_sale_status()/check_invoice_status() read-back
    (`in_status_after`).

    Exactly one of `sale`/`work_order` is set per row — a plain second
    nullable FK rather than a GenericForeignKey, since this only ever has
    these two hosts (mirrors how `Invoice` already splits payment storage by
    host rather than generalizing)."""

    RESULT_CHOICES = [
        ('success', 'Trigger Succeeded'),
        ('failed', 'Trigger Failed'),
        # The trigger may have reached IN but no answer came back: treated like
        # a success for the double-charge cooldown.
        ('unknown', 'Trigger Unconfirmed'),
    ]

    sale = models.ForeignKey(Sale, on_delete=models.CASCADE, related_name='charge_attempts', null=True, blank=True)
    work_order = models.ForeignKey(WorkOrder, on_delete=models.CASCADE, related_name='charge_attempts', null=True, blank=True)
    invoice_ninja_id = models.CharField(max_length=100, blank=True)
    amount = models.DecimalField(max_digits=10, decimal_places=2, help_text='Server-computed amount at the moment of the attempt.')
    initiated_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='payment_charge_attempts')
    initiated_at = models.DateTimeField(auto_now_add=True)
    result = models.CharField(max_length=10, choices=RESULT_CHOICES)
    in_status_after = models.CharField(max_length=50, blank=True, help_text='IN status read back immediately after the trigger (often still Draft/Sent — the charge is async).')
    error_message = models.TextField(blank=True)

    class Meta:
        db_table = 'payment_charge_attempts'
        ordering = ['-initiated_at']
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(sale__isnull=False, work_order__isnull=True)
                    | models.Q(sale__isnull=True, work_order__isnull=False)
                ),
                name='payment_charge_attempt_exactly_one_host',
            ),
        ]

    def clean(self):
        from django.core.exceptions import ValidationError
        if bool(self.sale_id) == bool(self.work_order_id):
            raise ValidationError('Exactly one of sale/work_order must be set.')

    @property
    def host(self):
        return self.sale or self.work_order

    @property
    def host_number(self):
        return self.sale.sale_number if self.sale_id else self.work_order.work_order_number

    def __str__(self):
        return f'{self.host_number} — {self.get_result_display()} ({timezone.localtime(self.initiated_at):%Y-%m-%d %H:%M})'


class InvoiceNinjaRequest(models.Model):
    """One thing MB asked Invoice Ninja to do: create a client or an invoice,
    record a payment, or charge a card on file. The row is written BEFORE MB
    calls IN and is the claim: at most one active request per host and lane
    (a partial unique constraint), so a second click is refused by the
    database, not by a check that can race. Only the request holding `token`
    can move it on. `payload` is exactly what was sent, so a retry after a
    lost answer resends that and MB records those details, never a later
    form's. A request IN may or may not have acted on, that MB cannot settle
    by looking, is `held` until a person has checked; that is what a hold is.
    Each row keeps its own outcome and who resolved it. See invoice_ninja.py
    and mb-docs DESIGN-in-request-records.md."""

    KIND_CLIENT = 'client'
    KIND_INVOICE = 'invoice'
    KIND_PAYMENT = 'payment'
    KIND_CHARGE = 'charge'
    KIND_CHOICES = [
        (KIND_CLIENT, 'Create client'),
        (KIND_INVOICE, 'Create invoice'),
        (KIND_PAYMENT, 'Record payment'),
        (KIND_CHARGE, 'Charge card on file'),
    ]
    # Payments and charges share a lane: two money requests on one record
    # never overlap.
    LANES = {KIND_CLIENT: 'client', KIND_INVOICE: 'invoice', KIND_PAYMENT: 'money', KIND_CHARGE: 'money'}

    SENDING = 'sending'
    UNKNOWN = 'unknown'
    HELD = 'held'
    QUEUED = 'queued'
    DONE = 'done'
    FAILED = 'failed'
    CLEARED = 'cleared'
    LAPSED = 'lapsed'
    STATE_CHOICES = [
        (SENDING, 'Being sent'),
        (UNKNOWN, 'No answer yet'),
        (HELD, 'Waiting for a person'),
        (QUEUED, 'Charge started'),
        (DONE, 'Done'),
        (FAILED, 'Not done'),
        (CLEARED, 'Cleared by a person'),
        (LAPSED, 'Charge window passed'),
    ]
    ACTIVE = (SENDING, UNKNOWN, HELD, QUEUED)

    client = models.ForeignKey(Client, on_delete=models.CASCADE, null=True, blank=True, related_name='in_requests')
    work_order = models.ForeignKey(WorkOrder, on_delete=models.CASCADE, null=True, blank=True, related_name='in_requests')
    sale = models.ForeignKey(Sale, on_delete=models.CASCADE, null=True, blank=True, related_name='in_requests')
    kind = models.CharField(max_length=10, choices=KIND_CHOICES)
    lane = models.CharField(max_length=10)
    state = models.CharField(max_length=10, choices=STATE_CHOICES, default=SENDING)
    key = models.CharField(max_length=64, unique=True)
    token = models.CharField(max_length=64)
    payload = models.JSONField(default=dict)
    base_invoice_id = models.CharField(max_length=100, blank=True, default='')
    in_id = models.CharField(max_length=100, blank=True, default='')
    in_number = models.CharField(max_length=100, blank=True, default='')
    reason = models.TextField(blank=True, default='')
    error = models.TextField(blank=True, default='')
    started_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    started_at = models.DateTimeField()
    # Renewed by the owner right before every call to IN. A request with no
    # activity for invoice_ninja.IN_FLIGHT is gone (a crash, a killed worker).
    active_at = models.DateTimeField()
    # Goes up each time another request takes this one over. A person's
    # "I checked" applies only to the generation they were shown.
    generation = models.PositiveIntegerField(default=1)
    finished_at = models.DateTimeField(null=True, blank=True)
    resolved_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    resolved_at = models.DateTimeField(null=True, blank=True)
    resolved_note = models.TextField(blank=True, default='')

    class Meta:
        db_table = 'invoice_ninja_requests'
        ordering = ['-started_at']
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(client__isnull=False, work_order__isnull=True, sale__isnull=True)
                    | models.Q(client__isnull=True, work_order__isnull=False, sale__isnull=True)
                    | models.Q(client__isnull=True, work_order__isnull=True, sale__isnull=False)
                ),
                name='in_request_exactly_one_host',
            ),
            *[
                models.UniqueConstraint(
                    fields=[host, 'lane'],
                    condition=models.Q(**{f'{host}__isnull': False}, state__in=['sending', 'unknown', 'held', 'queued']),
                    name=f'in_request_one_active_per_{host}_lane',
                )
                for host in ('client', 'work_order', 'sale')
            ],
        ]

    @property
    def host(self):
        return self.client or self.work_order or self.sale

    @property
    def looks_lost(self):
        """Sent and unanswered, or 'being sent' by a request with no activity
        for longer than any one call can take (invoice_ninja.IN_FLIGHT)."""
        from core.invoice_ninja import IN_FLIGHT
        return self.state == self.UNKNOWN or (
            self.state == self.SENDING and timezone.now() - self.active_at >= IN_FLIGHT)

    def __str__(self):
        return f'{self.get_kind_display()} for {self.host} — {self.get_state_display()}'


class OrgCredential(models.Model):
    """Shared organizational credential vault entry. Encrypted at rest."""

    CATEGORY_CHOICES = [
        ('email',   'Email'),
        ('remote',  'Remote Support'),
        ('cloud',   'Cloud'),
        ('network', 'Network'),
        ('vendor',  'Vendor'),
        ('other',   'Other'),
    ]

    name         = models.CharField(max_length=200)
    username     = EncryptedCharField(max_length=255, blank=True)
    password     = EncryptedCharField(max_length=255, blank=True)
    url          = models.URLField(blank=True)
    category     = models.CharField(max_length=20, choices=CATEGORY_CHOICES, default='other', db_index=True)
    notes        = EncryptedTextField(blank=True)
    admin_only   = models.BooleanField(default=False, help_text='Restrict to administrators only')
    created_by   = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='org_credentials_created')
    created_at   = models.DateTimeField(auto_now_add=True)
    updated_at   = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['category', 'name']

    def __str__(self):
        return f'{self.name} ({self.get_category_display()})'


class CredentialAccessLog(models.Model):
    """Audit log — every reveal, copy, edit, or delete of an OrgCredential."""

    ACTION_CHOICES = [
        ('viewed',  'Viewed'),
        ('edited',  'Edited'),
        ('deleted', 'Deleted'),
    ]

    credential  = models.ForeignKey(OrgCredential, on_delete=models.CASCADE, related_name='access_logs')
    user        = models.ForeignKey(User, on_delete=models.SET_NULL, null=True)
    action      = models.CharField(max_length=20, choices=ACTION_CHOICES)
    accessed_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-accessed_at']

    def __str__(self):
        return f'{self.user} {self.action} "{self.credential.name}" at {timezone.localtime(self.accessed_at):%Y-%m-%d %H:%M}'


class DeviceCredentialAccessLog(models.Model):
    """Audit log — every reveal or edit of a Device's encrypted credentials."""

    ACTION_CHOICES = [
        ('viewed', 'Viewed'),
        ('edited', 'Edited'),
    ]

    device      = models.ForeignKey('Device', on_delete=models.CASCADE, related_name='credential_logs')
    user        = models.ForeignKey(User, on_delete=models.SET_NULL, null=True)
    action      = models.CharField(max_length=20, choices=ACTION_CHOICES)
    field       = models.CharField(max_length=50, blank=True, help_text='Which field was revealed (username/password)')
    # Job context — which ticket or work order the reveal/edit was performed from.
    # Null means it happened on the device page itself (no job context).
    ticket      = models.ForeignKey('Ticket', on_delete=models.SET_NULL, null=True, blank=True, related_name='device_credential_logs')
    work_order  = models.ForeignKey('WorkOrder', on_delete=models.SET_NULL, null=True, blank=True, related_name='device_credential_logs')
    # Set on an edit that overwrote an existing stored value. The previous value is
    # deliberately NOT retained — the log says who changed it and when; MB does not
    # accumulate a store of old secrets.
    replaced_existing = models.BooleanField(default=False)
    accessed_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-accessed_at']

    def __str__(self):
        return f'{self.user} {self.action} credentials on "{self.device.name}" at {timezone.localtime(self.accessed_at):%Y-%m-%d %H:%M}'


class MFAResetLog(models.Model):
    """Audit record — every reset (clearing) of a user's two-factor devices.

    Resets are lost-device recovery and a sensitive action, so each one is
    recorded: who was reset, who did it (null = CLI break-glass), and how.
    """

    SOURCE_CHOICES = [
        ('web', 'Web (admin)'),
        ('cli', 'CLI (break-glass)'),
    ]

    target     = models.ForeignKey(User, on_delete=models.CASCADE, related_name='mfa_resets')
    actor      = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name='mfa_resets_performed',
                                   help_text='User who performed the reset. Null = CLI break-glass.')
    source     = models.CharField(max_length=10, choices=SOURCE_CHOICES, default='web')
    note       = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        who = self.actor or 'CLI break-glass'
        return f'MFA reset for {self.target} by {who} ({self.source}) at {timezone.localtime(self.created_at):%Y-%m-%d %H:%M}'


def reset_user_mfa(target, actor=None, source='web', note=''):
    """Clear all OTP devices for ``target`` and record an MFAResetLog.

    Shared by the admin web view and the reset_mfa break-glass command so both
    paths leave an identical audit trail. Returns the created MFAResetLog.
    """
    from django_otp import devices_for_user
    count = 0
    for device in list(devices_for_user(target)):
        device.delete()
        count += 1
    if note:
        note = note[:255]
    log = MFAResetLog.objects.create(
        target=target, actor=actor, source=source, note=note,
    )
    return log, count


class StatusDefinition(models.Model):
    """Configurable status labels and colors for tickets and work orders."""

    ENTITY_CHOICES = [
        ('ticket',     'Ticket'),
        ('workorder',  'Work Order'),
    ]

    entity_type = models.CharField(max_length=20, choices=ENTITY_CHOICES, db_index=True)
    slug        = models.CharField(max_length=50)
    label       = models.CharField(max_length=100)
    color       = models.CharField(max_length=7, default='#E5E7EB', help_text='Background color hex (e.g. #DBEAFE)')
    is_system   = models.BooleanField(default=False, help_text='System statuses cannot be deleted.')
    is_active   = models.BooleanField(default=True)
    # A status an ACTION owns, which a person must not set by hand. "Converted to
    # Work Order" is the case this exists for: it was offered in the ticket status
    # dropdown, where choosing it renamed the ticket and created no work order,
    # while also hiding the button that does the real thing. A status that names an
    # action has to perform it or not be offered. Still shown on the ticket, still
    # filterable, still visible in Settings; just not hand-settable.
    operator_selectable = models.BooleanField(
        default=True,
        help_text='Uncheck for statuses only an action may set (e.g. Converted to '
                  'Work Order). Hidden from the status dropdowns; still displayed '
                  'and still filterable.',
    )
    sort_order  = models.IntegerField(default=0)

    class Meta:
        ordering = ['entity_type', 'sort_order', 'label']
        unique_together = [('entity_type', 'slug')]

    def __str__(self):
        return f'{self.get_entity_type_display()} — {self.label}'

    def text_color(self):
        """Return a contrasting text color (dark or light) for this badge's background."""
        try:
            h = self.color.lstrip('#')
            r, g, b = int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
            luminance = (0.299 * r + 0.587 * g + 0.114 * b) / 255
            return '#1F2937' if luminance > 0.5 else '#F9FAFB'
        except Exception:
            return '#1F2937'


class Mileage(models.Model):
    """Travel logging for billing/expense tracking"""

    id = models.AutoField(primary_key=True)
    technician = models.ForeignKey(User, on_delete=models.CASCADE, related_name='mileage_entries')
    trip_date = models.DateField(db_index=True)
    from_location = models.CharField(max_length=255, blank=True)
    to_location = models.CharField(max_length=255, blank=True)
    TRIP_TYPE_CHOICES = [('one_way', 'One-Way'), ('round_trip', 'Round Trip')]
    miles = models.DecimalField(max_digits=10, decimal_places=2, validators=[MinValueValidator(0)])
    trip_type = models.CharField(max_length=12, choices=TRIP_TYPE_CHOICES, default='round_trip')
    purpose = models.CharField(max_length=255, blank=True)
    work_order = models.ForeignKey(WorkOrder, on_delete=models.SET_NULL, null=True, blank=True, related_name='mileage')
    notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'mileage'
        ordering = ['-trip_date']
        indexes = [
            models.Index(fields=['technician', 'trip_date']),
            models.Index(fields=['work_order']),
        ]

    def __str__(self):
        return f"{self.technician.first_name} - {self.trip_date}: {self.miles} miles"


class Checklist(models.Model):
    """Templates of standard tasks for repair types"""

    id = models.AutoField(primary_key=True)
    repair_type = models.ForeignKey(RepairType, on_delete=models.CASCADE, related_name='checklists', null=True, blank=True)
    name = models.CharField(max_length=100)
    description = models.TextField(blank=True)
    is_active = models.BooleanField(default=True)
    is_default = models.BooleanField(default=False, help_text="Use as default for repair type")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'checklists'
        ordering = ['repair_type', 'name']
        indexes = [
            models.Index(fields=['repair_type', 'is_active']),
        ]

    def __str__(self):
        return self.name


class ChecklistItem(models.Model):
    """Flat bank of checklist tasks, each scoped to one or more device types."""

    id = models.AutoField(primary_key=True)
    name = models.CharField(max_length=255)
    # JSON list of DeviceType slugs, e.g. ["laptop","desktop"]. Empty = applies to all.
    # Empty list means "applies to all device types"
    device_types = models.JSONField(default=list, blank=True)
    sort_order = models.IntegerField(default=0)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'checklist_items'
        ordering = ['sort_order', 'name']

    def __str__(self):
        return self.name

    def applies_to(self, device_type):
        """Returns True if this item should appear for the given device type."""
        return not self.device_types or device_type in self.device_types


class TicketLock(models.Model):
    """Tracks who is currently viewing/editing a ticket to prevent collision"""

    ticket = models.OneToOneField(Ticket, on_delete=models.CASCADE, related_name='lock')
    locked_by = models.ForeignKey(User, on_delete=models.CASCADE, related_name='ticket_locks')
    locked_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'ticket_locks'

    def __str__(self):
        return f"{self.ticket.ticket_number} locked by {self.locked_by}"

    def is_expired(self):
        from django.conf import settings
        timeout = getattr(settings, 'TICKET_LOCK_TIMEOUT_MINUTES', 10)
        return (timezone.now() - self.locked_at).total_seconds() > timeout * 60


class TicketLink(models.Model):
    """Links two related or duplicate tickets together"""

    LINK_TYPE_CHOICES = [
        ('related', 'Related'),
        ('duplicate', 'Duplicate'),
    ]

    ticket_a = models.ForeignKey(Ticket, on_delete=models.CASCADE, related_name='links_as_a')
    ticket_b = models.ForeignKey(Ticket, on_delete=models.CASCADE, related_name='links_as_b')
    link_type = models.CharField(max_length=20, choices=LINK_TYPE_CHOICES, default='related')
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='ticket_links_created')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'ticket_links'
        unique_together = [('ticket_a', 'ticket_b')]

    def __str__(self):
        return f"{self.ticket_a.ticket_number} ↔ {self.ticket_b.ticket_number} ({self.link_type})"


class CatalogItem(models.Model):
    """A reusable Product or Service in MB's own catalog. Services lead (MB is built
    for services companies); the Product type exists for shops that sell/stock goods
    but never leads the design. Clicking one logs a LineItem — labor for a service,
    part for a product — prefilled from this item's name + price. MB OWNS this catalog;
    it is NOT synced from a billing backend, so it works regardless of backend.

    (Was QuickLaborItem — labor-only — before the Products & Services catalog.)"""

    ITEM_TYPE_CHOICES = [
        ('service', 'Service'),
        ('product', 'Product'),
    ]

    name = models.CharField(max_length=100, help_text='Display name, e.g. "Virus / Malware Removal" or "1TB SSD".')
    item_type = models.CharField(
        max_length=10, choices=ITEM_TYPE_CHOICES, default='service', db_index=True,
        help_text='Service (logs a labor line) or Product (logs a part line).',
    )
    category = models.CharField(max_length=100, help_text='Groups items by category, e.g. "Software"')
    print_description = models.TextField(
        blank=True,
        help_text='Client-facing description printed on documents. Leave blank to use the name.',
    )
    default_price = models.DecimalField(
        max_digits=10, decimal_places=2, null=True, blank=True,
        validators=[MinValueValidator(0)],
        help_text='Optional. Prefills the price when this item logs a line. Leave blank for no price.',
    )
    is_active = models.BooleanField(default=True)
    sort_order = models.IntegerField(default=0)

    class Meta:
        db_table = 'catalog_items'
        ordering = ['category', 'sort_order', 'name']

    def __str__(self):
        return f"{self.category} / {self.name}"

    @property
    def line_kind(self):
        """Map catalog vocab (Service/Product) to LineItem.KIND_CHOICES (labor/part)."""
        return 'part' if self.item_type == 'product' else 'labor'

    def get_print_description(self):
        return self.print_description.strip() if self.print_description.strip() else self.name


def line_amount(quantity, unit_price):
    """The total of one priced line: quantity x unit price, rounded to the cent
    with halves up. This is Invoice Ninja's own rule (it rounds each line, then
    adds them; checked against Invoice Ninja 5.13.43 on Oct 24 2026), so every
    MB total built from lines matches the invoice Invoice Ninja makes from them.
    The one place line money is rounded: use it, never a second rule."""
    from decimal import Decimal, ROUND_HALF_UP
    return (Decimal(str(quantity)) * Decimal(str(unit_price))).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)


class LineItem(models.Model):
    """A priced line on a work order (and, in a future phase, a quote).

    Deliberately GENERIC/attachable via a GenericForeignKey so the same primitive
    can hang off a WorkOrder now and a Quote later without a rebuild. MB captures
    and totals prices here; Invoice Ninja remains the billing authority — MB only
    suggests, it does not invoice."""

    KIND_CHOICES = [
        ('labor', 'Labor'),
        ('part', 'Part / Material'),
    ]

    content_type = models.ForeignKey(ContentType, on_delete=models.CASCADE)
    object_id = models.PositiveIntegerField()
    content_object = GenericForeignKey('content_type', 'object_id')

    kind = models.CharField(max_length=10, choices=KIND_CHOICES, default='labor', db_index=True)
    description = models.CharField(max_length=255, help_text='Line label, e.g. "Virus removal" or "1TB SSD".')
    quantity = models.DecimalField(max_digits=10, decimal_places=2, default=1, validators=[MinValueValidator(0)])
    unit_price = models.DecimalField(
        max_digits=10, decimal_places=2, null=True, blank=True, validators=[MinValueValidator(0)],
        help_text='Per-unit price. Blank = unpriced (not counted in the total).',
    )
    # Which catalog item this line came from (a Product or Service), kept for the
    # document print-description fallback. Null for free-text/custom lines — a line
    # never REQUIRES a catalog item. This is also the hook a future per-job
    # part-procurement build links to (cost/margin on the line).
    catalog_item = models.ForeignKey(
        'CatalogItem', on_delete=models.SET_NULL, null=True, blank=True, related_name='line_items',
    )
    notes = models.TextField(blank=True)
    logged_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='line_items_logged')
    logged_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'line_items'
        ordering = ['logged_at']
        indexes = [
            models.Index(fields=['content_type', 'object_id']),
            models.Index(fields=['kind']),
        ]

    def __str__(self):
        return f"{self.get_kind_display()}: {self.description}"

    @property
    def line_total(self):
        """quantity × unit_price rounded to the cent (line_amount), or None when
        the line is unpriced."""
        if self.unit_price is None:
            return None
        return line_amount(self.quantity, self.unit_price)

    def print_description(self):
        """Client-facing description for the repair report: explicit notes win,
        else the source button's print description."""
        if self.notes.strip():
            return self.notes.strip()
        if self.catalog_item:
            return self.catalog_item.get_print_description()
        return ''


class SiteSettings(models.Model):
    """Singleton — site-wide configuration editable from admin."""

    STORAGE_CHOICES = [
        ('local', 'Local Filesystem'),
        ('s3', 'S3-Compatible (AWS, B2, MinIO, Wasabi)'),
    ]

    max_attachment_size_mb = models.IntegerField(
        default=25,
        help_text='Maximum file upload size in megabytes.',
    )
    blocked_extensions = models.TextField(
        default='exe,bat,sh,ps1,cmd,vbs,jar,msi,scr,pif',
        help_text='Comma-separated list of blocked file extensions (without dots).',
    )
    storage_backend = models.CharField(
        max_length=10, choices=STORAGE_CHOICES, default='local',
        help_text='Changing backends requires updating ATTACHMENT_STORAGE_BACKEND in .env and restarting.',
    )
    local_storage_path = models.CharField(
        max_length=500, blank=True,
        help_text='Override for local storage path. Leave blank to use MEDIA_ROOT.',
    )
    s3_bucket_name = models.CharField(max_length=255, blank=True)
    s3_access_key = models.CharField(max_length=255, blank=True)
    s3_secret_key = EncryptedCharField(max_length=255, blank=True)
    s3_endpoint_url = models.CharField(
        max_length=255, blank=True,
        help_text='For B2/MinIO/Wasabi. Leave blank for AWS S3.',
    )
    s3_region = models.CharField(max_length=50, blank=True)

    # Email config
    email_enabled = models.BooleanField(
        default=False,
        help_text='Master switch — disabling this stops all automated outbound email.',
    )
    email_host = models.CharField(max_length=255, blank=True, help_text='e.g. mail.yourdomain.com')
    email_port = models.IntegerField(default=587)
    email_use_tls = models.BooleanField(default=True)
    email_username = models.CharField(max_length=255, blank=True)
    email_password = EncryptedCharField(max_length=255, blank=True)
    # From addresses live in SendingAddress rows (Settings > Outbound Email);
    # each kind of outgoing email uses its from_* pick below, else the default
    # row. The old email_from / email_sales_from fields became the seeded rows
    # in migration 0117.
    from_ticket_events = models.ForeignKey(
        'SendingAddress', on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
        help_text='Ticket event emails: auto-responder, replies, status changes, resolved.')
    from_customer_emails = models.ForeignKey(
        'SendingAddress', on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
        help_text='Emails a person sends by hand from a work record or customer, and one-click follow-ups.')
    from_quotes = models.ForeignKey(
        'SendingAddress', on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
        help_text='Quote emails from estimates.')
    from_receipts = models.ForeignKey(
        'SendingAddress', on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
        help_text='Receipt emails from sales.')
    from_reports = models.ForeignKey(
        'SendingAddress', on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
        help_text='Repair report emails from work orders.')
    from_internal = models.ForeignKey(
        'SendingAddress', on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
        help_text='Internal shop notifications to techs and admins.')

    # Auto-responder suppression patterns (newline-separated fnmatch patterns)
    email_suppression_patterns = models.TextField(
        default='noreply@*\nno-reply@*\ndonotreply@*\nmailer-daemon@*\npostmaster@*\nbounce@*',
        help_text='One fnmatch pattern per line. Emails matching any pattern are suppressed.',
    )

    # Inbound email (IMAP / POP3)
    INBOUND_PROTOCOL_CHOICES = [
        ('imap', 'IMAP'),
        ('pop3', 'POP3'),
    ]
    inbound_email_enabled = models.BooleanField(
        default=False,
        help_text='Enable polling the mailbox for incoming tickets and replies.',
    )
    inbound_protocol = models.CharField(
        max_length=10, choices=INBOUND_PROTOCOL_CHOICES, default='imap',
    )
    inbound_host = models.CharField(max_length=255, blank=True, help_text='e.g. mail.yourdomain.com')
    inbound_port = models.IntegerField(default=993, help_text='993 for IMAP SSL, 995 for POP3 SSL, 143/110 without SSL.')
    inbound_ssl = models.BooleanField(default=True)
    inbound_username = models.CharField(max_length=255, blank=True)
    inbound_password = EncryptedCharField(max_length=255, blank=True)
    inbound_folder = models.CharField(max_length=100, default='INBOX', help_text='IMAP folder to poll. Ignored for POP3.')
    inbound_delete_after_fetch = models.BooleanField(
        default=False,
        help_text='Delete messages after processing (IMAP). POP3 always deletes. Default: mark as read.',
    )
    strip_quoted_replies = models.BooleanField(
        default=True,
        help_text='Strip quoted reply text (> lines, On … wrote: blocks) from inbound replies.',
    )
    ticket_reopen_window_days = models.PositiveIntegerField(
        default=14,
        help_text='A client reply to a resolved ticket within this many days '
                  'threads in and flags it for review, but leaves it resolved; a tech '
                  'reopens or dismisses it explicitly. When the window runs out the '
                  'ticket is marked Closed automatically (no email to the client), '
                  'and a later reply starts a new ticket linked to the old one.',
    )

    # Internal notification email — who the SHOP hears from when work arrives.
    # Assigned-tech notifications (a ticket handed to you; a customer reply on
    # your ticket) are always on when outbound email is; only the new-ticket
    # audience is configurable, because who catches brand-new work is shop
    # policy (solo owner today, a rotation or dispatcher at a bigger shop).
    notify_new_ticket = models.BooleanField(
        default=False,
        help_text='Email the recipients below when a new ticket arrives.',
    )
    notify_new_ticket_users = models.ManyToManyField(
        'User', blank=True, related_name='+',
        help_text='Who is emailed about new tickets (and replies on unassigned tickets). Blank = every admin.',
    )

    # MFA enforcement
    require_mfa = models.BooleanField(
        default=False,
        help_text='Force all users to enroll in TOTP two-factor authentication before accessing the app.',
    )

    inbound_default_client_name = models.CharField(
        max_length=255, blank=True, default='',
        help_text='When no client matches the sender email, new tickets are filed under a new client. Leave blank to auto-name from the sender email domain.',
    )

    # Client-type default SLA — every ticket gets a response clock at creation,
    # driven solely by who the client is (help topic has no say). Blank = no
    # auto-assignment (existing manual sla_plan picker on the ticket form still works).
    default_business_sla = models.ForeignKey(
        'SLAPlan', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='+',
        help_text='Default SLA plan for business clients. New tickets inherit this unless one is picked manually.',
    )
    default_residential_sla = models.ForeignKey(
        'SLAPlan', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='+',
        help_text='Default SLA plan for residential clients (also covers the Unsorted bucket until triaged).',
    )

    # Company Info (used in repair report header and nav)
    company_name = models.CharField(max_length=255, blank=True, default='',
        help_text='Your business name. Appears on repair reports and the nav bar.')
    company_address_line1 = models.CharField(max_length=255, blank=True, default='',
        help_text='Street address, e.g. 235 Coolidge St.')
    company_address_line2 = models.CharField(max_length=255, blank=True, default='',
        help_text='City, State ZIP, e.g. Silverton, OR 97381')
    company_phone = models.CharField(max_length=50, blank=True, default='')
    company_email = models.EmailField(blank=True, default='')
    time_zone = models.CharField(
        max_length=64, default=default_time_zone, validators=[validate_time_zone],
        help_text='The zone MB works out dates and times in, e.g. America/Los_Angeles.',
    )
    company_logo = models.ImageField(
        upload_to='company/', blank=True, null=True,
        help_text='PNG or JPG. Displayed on quotes, receipts, and repair reports.',
    )

    # Email branding — independent of the app's look. Blank values fall back to
    # the company logo / app Title Bar color, so existing installs are unaffected.
    email_logo = models.ImageField(
        upload_to='email/', blank=True, null=True,
        help_text='Logo shown in outgoing emails. Leave blank to use the company logo.',
    )
    email_header_color = models.CharField(
        max_length=7, blank=True, default='',
        help_text='Header bar color for outgoing emails (e.g. #1f5f5b). Leave blank to use the app Title Bar color.',
    )

    # Mileage / Google Maps
    google_maps_api_key = EncryptedCharField(
        max_length=255, blank=True,
        help_text='Google Maps API key with Distance Matrix API enabled. Restrict to Distance Matrix API in Google Cloud Console.',
    )
    shop_address = models.CharField(
        max_length=255, blank=True,
        help_text='Shop address used as the origin for onsite mileage calculations (e.g. 235 Coolidge St. Silverton Oregon 97381).',
    )

    # Invoice Ninja integration (Phase B — one-directional draft push from a WO).
    # MB captures/totals prices; IN stays the billing authority.
    invoice_ninja_enabled = models.BooleanField(
        default=False, help_text='Enable the "Send to Invoice Ninja" action on work orders.',
    )
    invoice_ninja_url = models.CharField(
        max_length=255, blank=True,
        help_text='Invoice Ninja API base URL. Cloud: https://invoicing.co — self-hosted: your server URL.',
    )
    invoice_ninja_token = EncryptedCharField(
        max_length=255, blank=True,
        help_text='IN API token (Settings → Account Management → Integrations → API Tokens). Stored encrypted.',
    )
    # Link-once cache of the standing IN "Walk-In" client used for anonymous counter
    # sales. NOT a user-facing setting — populated automatically on the first walk-in
    # push (same "link once, don't sync" philosophy as Client.invoice_ninja_id).
    invoice_ninja_walkin_client_id = models.CharField(max_length=100, blank=True, default='')

    # ── Backup destinations + schedule (Settings → Maintenance → Backups) ───
    # Config lives here; Django renders plain files (backup-config.env +
    # .rclone.conf) that the out-of-band scripts read. The MB VM is NEVER a
    # backup destination — a run stages the archive on the VM only transiently
    # to build/verify it, ships to the enabled destination(s), then deletes the
    # staged copy. Real destinations are onsite (off-box mounted path) and/or
    # offsite (S3). See core/backup_ops.py + scripts/mb_backup.sh.
    BACKUP_RETENTION_MODES = [
        ('count', 'Keep N most recent'),
        ('age',   'Keep N days'),
    ]

    # Onsite: a NAS/network share reached over SMB — MB connects to it directly via
    # rclone, exactly like the offsite S3 case. No OS-level mount, no sudo, no
    # /etc/fstab, on any box, ever.
    backup_onsite_enabled = models.BooleanField(
        default=False, help_text='Ship each backup to an onsite NAS/network share (SMB).',
    )
    backup_onsite_host = models.CharField(
        max_length=255, blank=True, default='',
        help_text='NAS IP address or hostname (e.g. 192.0.2.50).',
    )
    backup_onsite_share = models.CharField(
        max_length=255, blank=True, default='',
        help_text='Share name on the NAS (e.g. VM).',
    )
    backup_onsite_username = models.CharField(max_length=255, blank=True, default='')
    backup_onsite_password = EncryptedCharField(
        max_length=255, blank=True,
        help_text='Stored encrypted.',
    )
    backup_onsite_folder = models.CharField(
        max_length=255, blank=True, default='',
        help_text='Optional subfolder within the share (e.g. mb-backups).',
    )
    backup_onsite_retention_mode = models.CharField(
        max_length=5, choices=BACKUP_RETENTION_MODES, default='count',
    )
    backup_onsite_retention_value = models.PositiveIntegerField(
        default=14, help_text='Onsite retention: number of copies (count) or days (age).',
    )
    backup_onsite_schedule_days = models.CharField(
        max_length=64, default='daily',
        help_text="Onsite schedule: 'daily' or CSV of weekday tokens (mon,tue,...).",
    )
    backup_onsite_schedule_times = models.CharField(
        max_length=255, default='02:00',
        help_text='Onsite run times: CSV of HH:MM (e.g. 06:00,18:00).',
    )

    # Offsite: S3-compatible (Backblaze B2, AWS S3, Wasabi, MinIO) via rclone.
    backup_offsite_enabled = models.BooleanField(
        default=False, help_text='Ship each backup offsite to an S3-compatible bucket.',
    )
    backup_s3_endpoint = models.CharField(
        max_length=255, blank=True, default='',
        help_text='S3 endpoint host (e.g. s3.us-west-002.backblazeb2.com).',
    )
    backup_s3_region = models.CharField(
        max_length=64, blank=True, default='',
        help_text='S3 region (optional; some providers require it, e.g. us-west-002).',
    )
    backup_s3_bucket = models.CharField(
        max_length=255, blank=True, default='',
        help_text='S3 bucket name for backups.',
    )
    backup_s3_path = models.CharField(
        max_length=255, blank=True, default='',
        help_text='Optional folder/prefix inside the bucket (e.g. murphys-bench).',
    )
    backup_s3_access_key = EncryptedCharField(
        max_length=255, blank=True,
        help_text='S3 access key ID. Stored encrypted.',
    )
    backup_s3_secret_key = EncryptedCharField(
        max_length=255, blank=True,
        help_text='S3 secret access key. Stored encrypted.',
    )
    backup_offsite_retention_mode = models.CharField(
        max_length=5, choices=BACKUP_RETENTION_MODES, default='age',
    )
    backup_offsite_retention_value = models.PositiveIntegerField(
        default=30, help_text='Offsite retention: number of copies (count) or days (age).',
    )
    backup_offsite_schedule_days = models.CharField(
        max_length=64, default='daily',
        help_text="Offsite schedule: 'daily' or CSV of weekday tokens (mon,tue,...).",
    )
    backup_offsite_schedule_times = models.CharField(
        max_length=255, default='02:00',
        help_text='Offsite run times: CSV of HH:MM (e.g. 02:00).',
    )
    # Each destination has its OWN schedule (onsite typically frequent, offsite
    # less so). scripts/backup_scheduler.sh (5-min tick) fires a backup to exactly
    # the destinations due at that tick; if both are due it ships one snapshot to both.

    # Status badge colors — hex values rendered as CSS variables

    # Site logo (displayed in nav bar; separate from company_logo on reports)
    # Room accents on the Tabler frame (ruled Aug 21 2026: per-shop adjustable).
    # A room shows which room it is by looking different; these are the looks.
    color_room_register = models.CharField(max_length=7, default='#2fb344', blank=True)
    color_room_desk     = models.CharField(max_length=7, default='#ae3ec9', blank=True)
    color_room_office   = models.CharField(max_length=7, default='#6c7a91', blank=True)
    site_logo = models.ImageField(
        upload_to='site/', blank=True, null=True,
        help_text='Logo shown in the nav bar. PNG recommended. Leave blank to show text.',
    )

    # Login page logo (its own slot — the login screen has room for a richer/larger mark
    # than the small nav bar; detailed logos look good here, simple ones in the nav).
    login_logo = models.ImageField(
        upload_to='login/', blank=True, null=True,
        help_text='Logo shown on the login page. Leave blank to show text. Detailed logos work well here.',
    )

    # Site palette
    color_accent      = models.CharField(max_length=7, default='#2563eb', blank=True)  # blue-600 — links, buttons

    # Owner/admin dashboard — bg + text per surface, so each tile/card/backlog
    # tier is fully themeable in Settings > Colors (defaults are the mockup pastels).

    # ⚠ NOT a cosmetic timestamp — this is the guard that stops `seed_demo_data`
    # injecting fake clients into a real shop. scripts/install.sh stamps it once the
    # install completes, so a re-run (the documented recovery path) declines to seed
    # no matter what the tables contain. It has to live in the DATABASE, not on disk:
    # a shop that restores a backup onto a new box is still an initialised install,
    # and a disk marker would not survive that.
    install_initialized_at = models.DateTimeField(
        null=True, blank=True,
        help_text='Set once when the install is first completed. Blocks demo-data seeding.',
    )

    class Meta:
        db_table = 'site_settings'
        verbose_name = 'Site Settings'
        verbose_name_plural = 'Site Settings'

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        pass  # Singleton — prevent deletion

    @classmethod
    def get(cls):
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj

    def get_blocked_extensions(self):
        return [e.strip().lower().lstrip('.') for e in self.blocked_extensions.split(',') if e.strip()]


class Attachment(models.Model):
    """File attachment linked to any model via GenericForeignKey."""

    content_type = models.ForeignKey(ContentType, on_delete=models.CASCADE)
    object_id = models.PositiveIntegerField()
    content_object = GenericForeignKey('content_type', 'object_id')

    file = models.FileField(upload_to=attachment_upload_path, storage=private_attachment_storage)
    original_filename = models.CharField(max_length=255)
    mime_type = models.CharField(max_length=100, blank=True)
    size_bytes = models.PositiveIntegerField(default=0)
    uploaded_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, related_name='attachments',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'attachments'
        ordering = ['created_at']
        indexes = [
            models.Index(fields=['content_type', 'object_id']),
        ]

    def __str__(self):
        return self.original_filename

    @property
    def size_display(self):
        if self.size_bytes < 1024:
            return f'{self.size_bytes} B'
        elif self.size_bytes < 1024 ** 2:
            return f'{self.size_bytes / 1024:.1f} KB'
        else:
            return f'{self.size_bytes / 1024 ** 2:.1f} MB'

    @property
    def extension(self):
        return os.path.splitext(self.original_filename)[1].lstrip('.').lower()


class CannedResponseCategory(models.Model):
    STREAM_CUSTOMER = 'customer'
    STREAM_INTERNAL = 'internal'
    STREAM_CHOICES = [
        (STREAM_CUSTOMER, 'Customer Notes'),
        (STREAM_INTERNAL, 'Tech Notes (Internal)'),
    ]

    stream = models.CharField(max_length=20, choices=STREAM_CHOICES)
    name = models.CharField(max_length=100)
    sort_order = models.PositiveIntegerField(default=0)

    class Meta:
        db_table = 'canned_response_categories'
        ordering = ['stream', 'sort_order', 'name']

    def __str__(self):
        return self.name


class CannedResponse(models.Model):
    STREAM_CUSTOMER = 'customer'
    STREAM_INTERNAL = 'internal'
    STREAM_CHOICES = [
        (STREAM_CUSTOMER, 'Customer Notes'),
        (STREAM_INTERNAL, 'Tech Notes (Internal)'),
    ]

    stream = models.CharField(max_length=20, choices=STREAM_CHOICES)
    category = models.ForeignKey(
        CannedResponseCategory, on_delete=models.SET_NULL,
        null=True, blank=True, related_name='responses'
    )
    label = models.CharField(max_length=100)
    body = models.TextField()
    sort_order = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'canned_responses'
        ordering = ['stream', 'category__sort_order', 'sort_order', 'label']

    def __str__(self):
        return self.label


class SendingAddress(models.Model):
    """An identity outgoing email is sent as: "Shamrock Sales <sales@…>".

    The list lives in Settings > Outbound Email; each kind of outgoing mail
    (ticket events, hand-sent customer email, quotes, receipts, reports,
    internal notifications) points at one of these via the SiteSettings
    from_* fields, defaulting to the row marked default. Rows normally ride
    the shop's main outbound SMTP server; the optional login fields exist for
    mail hosts that refuse a From address that does not match the
    authenticated account — anything left blank falls back to the main
    server's setting, field by field.
    """

    display_name = models.CharField(
        max_length=100, blank=True,
        help_text='Shown before the address, e.g. "Shamrock Sales". Blank = address only.')
    email = models.EmailField()
    is_default = models.BooleanField(
        default=False,
        help_text='Used by every kind of outgoing email that has no address of its own.')
    smtp_host = models.CharField(max_length=255, blank=True, default='')
    smtp_port = models.IntegerField(null=True, blank=True)
    smtp_use_tls = models.BooleanField(default=True)
    smtp_username = models.CharField(max_length=255, blank=True, default='')
    smtp_password = EncryptedCharField(max_length=255, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'sending_addresses'
        ordering = ['-is_default', 'email']
        verbose_name_plural = 'Sending addresses'

    def __str__(self):
        return self.label

    @property
    def label(self):
        """What the UI shows: name and address, unquoted. Never put this on the
        wire; from_header is the mail-safe form."""
        if self.display_name:
            return f'{self.display_name} <{self.email}>'
        return self.email

    @property
    def from_header(self):
        # formataddr quotes a display name that carries a comma, period, or
        # other address specials ("Shamrock Computer Services, LLC"); the bare
        # f-string form parsed as two addresses and failed at send.
        if self.display_name:
            from email.utils import formataddr
            return formataddr((self.display_name, self.email))
        return self.email

    @property
    def has_own_login(self):
        return bool(self.smtp_host or self.smtp_username)

    @classmethod
    def get_default(cls):
        # Deliberately NO fall-through to "any row": an install whose only
        # address is a special-purpose one (the migrated sales address, say)
        # must not have that row quietly become the sender for everything.
        # No default means the company-email fallback in _connection_and_from.
        # (Review round 1 finding.)
        return cls.objects.filter(is_default=True).first()

    def save(self, *args, **kwargs):
        # Single default, same pattern as EmailSignature. Only a NEWLY created
        # row auto-promotes when no default exists — editing an existing
        # special-purpose row must never quietly make it the global sender.
        if self.is_default:
            SendingAddress.objects.exclude(pk=self.pk).update(is_default=False)
        elif self._state.adding and not SendingAddress.objects.filter(is_default=True).exists():
            self.is_default = True
        super().save(*args, **kwargs)


class EmailSignature(models.Model):
    """Reusable email signature blocks. One can be marked as default."""

    name        = models.CharField(max_length=100, unique=True)
    body        = models.TextField(help_text='Appended below the email body.')
    # 'html' since migration 0118 (the formatting editor); 'text' only exists
    # so an unconverted body still renders correctly.
    body_format = models.CharField(max_length=5, default='html',
                                   choices=[('text', 'Plain text'), ('html', 'HTML')])
    is_default  = models.BooleanField(default=False, help_text='Used when a template has no signature assigned.')
    created_at  = models.DateTimeField(auto_now_add=True)
    updated_at  = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'email_signatures'
        ordering = ['-is_default', 'name']

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        # Enforce single default
        if self.is_default:
            EmailSignature.objects.exclude(pk=self.pk).update(is_default=False)
        super().save(*args, **kwargs)


class EmailTemplate(models.Model):
    """Trigger-based email templates sent to clients on ticket events."""

    TRIGGER_CHOICES = [
        ('ticket_created', 'Ticket Created (auto-responder)'),
        ('reply_added', 'Customer-Visible Reply Added'),
        ('status_changed', 'Status Changed'),
        ('ticket_resolved', 'Ticket Resolved'),
    ]

    # Event templates carry a trigger and are sent by code. Custom templates
    # (Mike, Aug 21 2026: "what if I want 5, or 8?") carry a name instead and
    # are sent by a person from a Work Record or Client Hub, or by a follow-up.
    trigger = models.CharField(max_length=30, choices=TRIGGER_CHOICES, unique=True, null=True, blank=True)
    name = models.CharField(max_length=100, blank=True, help_text='Custom templates only; event templates are named by their event.')
    subject_template = models.CharField(
        max_length=255,
        help_text='Django template syntax. Variables: {{ ticket.ticket_number }}, {{ ticket.subject }}, {{ customer_name }}, {{ client.name }}, {{ contact.first_name }}, {{ status }}, {{ tech_name }}',
    )
    body_template = models.TextField(
        help_text='Email body (HTML from the formatting editor). Same template variables available.',
    )
    # 'html' since migration 0118 (the formatting editor); 'text' only exists
    # so an unconverted body still renders correctly.
    body_format = models.CharField(max_length=5, default='html',
                                   choices=[('text', 'Plain text'), ('html', 'HTML')])
    signature = models.ForeignKey(
        'EmailSignature',
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='templates',
        help_text='Leave blank to use the default signature.',
    )
    is_active = models.BooleanField(default=True)
    # Custom templates only: offer this as a one-click send button on finished
    # tickets and work orders (the PCRT-style follow-up).
    quick_send = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'email_templates'
        ordering = ['trigger', 'name']

    @property
    def is_custom(self):
        return not self.trigger

    @property
    def label(self):
        return self.name if self.is_custom else self.get_trigger_display()

    def __str__(self):
        return self.label


class FollowUpQuerySet(models.QuerySet):
    def open(self):
        return self.filter(done_at__isnull=True)

    def due(self):
        from django.utils import timezone
        return self.open().filter(due_on__lte=timezone.localdate())


class FollowUp(models.Model):
    """The record of a follow-up email sent to a customer — created done by the
    one-click send button on a finished ticket or work order, shown in the
    customer's Relationship history (Mike, Aug 25 2026: one button, one email,
    one history record; the planned-touch worklist this model started as is
    gone). due_on/kind remain from that era and on old rows."""

    KIND_CHOICES = [
        ('thank_you', 'Thank-you'),
        ('satisfaction', 'Satisfaction check'),
        ('planned', 'Planned touch'),
        ('other', 'Other'),
    ]

    client = models.ForeignKey('Client', on_delete=models.CASCADE, null=True, blank=True, related_name='follow_ups')
    prospect = models.ForeignKey('Prospect', on_delete=models.CASCADE, null=True, blank=True, related_name='follow_ups')
    ticket = models.ForeignKey('Ticket', on_delete=models.SET_NULL, null=True, blank=True, related_name='follow_ups')
    work_order = models.ForeignKey('WorkOrder', on_delete=models.SET_NULL, null=True, blank=True, related_name='follow_ups')
    kind = models.CharField(max_length=20, choices=KIND_CHOICES, default='planned')
    note = models.TextField(blank=True)
    due_on = models.DateField(db_index=True)
    template = models.ForeignKey('EmailTemplate', on_delete=models.SET_NULL, null=True, blank=True, related_name='follow_ups',
                                 help_text='Email to send when this follow-up is carried out.')
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='follow_ups_created')
    created_at = models.DateTimeField(auto_now_add=True)
    done_at = models.DateTimeField(null=True, blank=True)
    done_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='follow_ups_done')
    # True on rows written by the one-click send. The row is created BEFORE the
    # email goes out (a claim), so the unique constraints below make "one email
    # per template per record" a database fact, not a check-then-act hope — and
    # a crash after SMTP but before done_at still leaves the claim blocking a
    # second send.
    via_quick_send = models.BooleanField(default=False)
    # Soft-hide from the Relationship history. Hiding never deletes the claim,
    # so tidying history can never re-arm the send button.
    hidden_at = models.DateTimeField(null=True, blank=True)

    objects = FollowUpQuerySet.as_manager()

    class Meta:
        db_table = 'follow_ups'
        ordering = ['due_on', 'created_at']
        constraints = [
            # Exactly one of client / prospect.
            models.CheckConstraint(
                name='follow_up_exactly_one_of_client_or_prospect',
                condition=(models.Q(client__isnull=False, prospect__isnull=True)
                           | models.Q(client__isnull=True, prospect__isnull=False)),
            ),
            # One quick-send per template per record, enforced by the DB.
            models.UniqueConstraint(
                fields=['template', 'work_order'],
                condition=models.Q(via_quick_send=True, work_order__isnull=False),
                name='one_quick_send_per_template_per_work_order',
            ),
            # No work_order__isnull condition here, deliberately: a claim made
            # from the work-order side carries the linked ticket, and a linked
            # ticket + work order is ONE work item (the Work Record principle).
            # This key is what stops a WO send and a ticket send from double-
            # emailing the same customer about the same job.
            models.UniqueConstraint(
                fields=['template', 'ticket'],
                condition=models.Q(via_quick_send=True, ticket__isnull=False),
                name='one_quick_send_per_template_per_ticket',
            ),
        ]

    @property
    def who(self):
        return self.client or self.prospect

    @property
    def who_name(self):
        if self.client_id:
            return self.client.name
        if self.prospect_id:
            return self.prospect.display_name
        return ''

    @property
    def is_overdue(self):
        from django.utils import timezone
        return self.done_at is None and self.due_on < timezone.localdate()

    @property
    def record(self):
        return self.work_order or self.ticket

    def __str__(self):
        return f'{self.get_kind_display()} for {self.who_name} on {self.due_on}'


class BlockedSender(models.Model):
    """Inbound email senders that are silently dropped — no ticket or reply created."""

    pattern = models.CharField(
        max_length=255, unique=True,
        help_text='Exact address or fnmatch pattern (e.g. spam@example.com or *@badomain.com).'
    )
    reason = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'blocked_senders'
        ordering = ['pattern']

    def __str__(self):
        return self.pattern


class SuppressedAddress(models.Model):
    """Exact email addresses that should never receive automated emails."""

    email = models.EmailField(unique=True)
    reason = models.CharField(max_length=255, blank=True, help_text='Why this address is suppressed.')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'suppressed_addresses'
        ordering = ['email']
        verbose_name_plural = 'Suppressed Addresses'

    def __str__(self):
        return self.email


class EmailSendLog(models.Model):
    """Audit log of every attempted outbound email — sent or suppressed."""

    STATUS_CHOICES = [
        ('sent', 'Sent'),
        ('suppressed', 'Suppressed'),
        ('failed', 'Failed'),
    ]

    REASON_CHOICES = [
        ('', 'N/A'),
        ('client_flag', 'Client suppress_emails flag'),
        ('pattern', 'Matched suppression pattern'),
        ('exact_address', 'Exact address suppression list'),
        ('no_address', 'No recipient address found'),
        ('no_template', 'No active template for trigger'),
        ('send_error', 'SMTP send error'),
        ('email_disabled', 'Outbound email disabled'),
    ]

    ticket = models.ForeignKey(Ticket, on_delete=models.SET_NULL, null=True, related_name='email_log')
    to_email = models.EmailField(blank=True)
    trigger = models.CharField(max_length=30)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES)
    reason = models.CharField(max_length=50, blank=True)
    detail = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'email_send_log'
        ordering = ['-created_at']

    def __str__(self):
        return f'{self.trigger} → {self.to_email} [{self.status}]'


class NotificationQuerySet(models.QuerySet):
    """The one place that decides what still wants a person's attention.

    A notice drops off when its underlying work is finished — the alert became a
    ticket and that ticket got closed, or the work order it pointed at was
    completed. That's a filter rather than a stored flag so it self-corrects: a
    reopened ticket brings its notice back for everyone it was sent to, and no
    backfill is needed for notices already sitting in the table.

    Rows are never deleted. `dismissed_at` only hides one; the recipient and
    `read_at` stay as the sole record of who saw an alert and when, which is
    accountability data in a shop with more than one tech and exists nowhere
    else in MB (the audit log records changes, not reads).
    """

    #: Work is finished — a notice pointing here has nothing left to prompt.
    SETTLED_TICKET_STATUSES = ('resolved', 'closed', 'converted')
    SETTLED_WO_STATUSES = ('completed', 'closed', 'cancelled')

    def live(self):
        """Notices still worth showing: not dismissed, work not yet settled."""
        return self.filter(dismissed_at__isnull=True).exclude(
            Q(ticket__isnull=False) & Q(ticket__status__in=self.SETTLED_TICKET_STATUSES)
        ).exclude(
            Q(work_order__isnull=False) & Q(work_order__status__in=self.SETTLED_WO_STATUSES)
        )

    def unread(self):
        return self.live().filter(is_read=False)


class Notification(models.Model):
    """An in-app alert for a user — e.g. an internal tech message that needs a
    timely response. Surfaced via the header bell with an unread count.

    The bell shows these alongside tickets awaiting a reply, but those are not
    rows here — `Ticket.needs_response` is state on the ticket, queried live.
    Keep it that way: it clears itself when a tech replies and stays correct when
    someone else picks the ticket up, neither of which a per-recipient row does.
    """

    KIND_CHOICES = [
        ('tech_message', 'Tech Message'),
        ('system_alert', 'System Alert'),
    ]

    recipient = models.ForeignKey(User, on_delete=models.CASCADE, related_name='notifications')
    actor = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    kind = models.CharField(max_length=30, choices=KIND_CHOICES, default='tech_message')
    text = models.CharField(max_length=255)
    ticket = models.ForeignKey(Ticket, on_delete=models.CASCADE, null=True, blank=True, related_name='notifications')
    work_order = models.ForeignKey(WorkOrder, on_delete=models.CASCADE, null=True, blank=True, related_name='notifications')
    is_read = models.BooleanField(default=False, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    read_at = models.DateTimeField(null=True, blank=True)
    # Hides the notice without destroying it — see NotificationQuerySet.
    dismissed_at = models.DateTimeField(null=True, blank=True, db_index=True)

    objects = NotificationQuerySet.as_manager()

    class Meta:
        db_table = 'notifications'
        ordering = ['-created_at']
        indexes = [models.Index(fields=['recipient', 'is_read'])]

    def __str__(self):
        return f'{self.kind} → {self.recipient} [{"read" if self.is_read else "unread"}]'

    def dismiss(self):
        if self.dismissed_at is None:
            self.dismissed_at = timezone.now()
            self.save(update_fields=['dismissed_at'])

    @property
    def target_url(self):
        from django.urls import reverse
        if self.ticket_id:
            return reverse('core:ticket_detail', args=[self.ticket_id])
        if self.work_order_id:
            return reverse('core:work_order_detail', args=[self.work_order_id])
        return reverse('core:notifications')


class InboundStuckDownload(models.Model):
    """A message in the mailbox whose download keeps failing. MB cannot read it,
    so it has no sender or Message-ID and no InboundEmailLog row. The row goes away
    once the message downloads or is no longer in the mailbox."""

    key = models.CharField(max_length=255, unique=True, help_text="The server's id for the message.")
    failures = models.PositiveSmallIntegerField(default=0)
    last_failed_at = models.DateTimeField()
    last_error = models.TextField(blank=True)
    alerted = models.BooleanField(default=False)

    class Meta:
        db_table = 'inbound_stuck_download'

    def __str__(self):
        return f'{self.key} ({self.failures} failures)'


class InboundEmailLog(models.Model):
    """Audit log for every message fetched from the inbound mailbox."""

    STATUS_CHOICES = [
        ('new_ticket', 'Created New Ticket'),
        ('new_ticket_linked', 'Created New Ticket (linked to a closed one)'),
        ('reply', 'Added Reply to Ticket'),
        ('reply_flagged', 'Reply Added to Closed Ticket (flagged)'),
        ('duplicate', 'Duplicate — Already Processed'),
        ('refused', 'Refused (blocked sender or suppressed client)'),
        ('failed', 'Failed, Will Retry'),
        ('gave_up', 'Gave Up, System Alert Raised'),
        ('handled', 'Handled by Hand'),
        # Before Nov 2026 every failure, and every refusal, was 'error', and a run
        # that died left 'processing' (migration 0122 relabels those
        # 'needs_review'). Either can hide a ticket the old code half-finished,
        # so if such an email arrives again it goes to a person, not a retry.
        ('error', 'Processing Error'),
        ('needs_review', 'Needs Review (from before this update)'),
        ('processing', 'Processing (claimed)'),
    ]

    message_id = models.CharField(
        max_length=500, blank=True, db_index=True,
        help_text='Email Message-ID header; for a message without one, '
                  '"no-message-id:sha256:" plus a hash of the raw message.')
    from_email = models.CharField(max_length=255, blank=True)
    subject = models.CharField(max_length=500, blank=True)
    ticket = models.ForeignKey(Ticket, on_delete=models.SET_NULL, null=True, blank=True, related_name='inbound_log')
    status = models.CharField(max_length=20, choices=STATUS_CHOICES)
    detail = models.TextField(blank=True)
    # Attempts started on this message, the first included.
    attempts = models.PositiveSmallIntegerField(default=1)
    # MB's own copy of the raw message while it is waiting to be retried.
    raw_copy = models.FileField(upload_to='inbound_retry/', storage=private_attachment_storage,
                                blank=True, max_length=255)
    # Fingerprint of raw_copy when it was saved, so damage to the file on disk can
    # be told apart from a different email reusing the same Message-ID.
    raw_copy_sha256 = models.CharField(max_length=64, blank=True)
    # Once the message is handled, the copy is kept until this time (so a backup
    # taken meanwhile still finds it), then deleted.
    copy_expires_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'inbound_email_log'
        ordering = ['-created_at']
        constraints = [
            # Atomic dedup: two log rows can never share a non-empty Message-ID.
            # This is what makes inbound dedup race-proof (claim-by-insert).
            models.UniqueConstraint(
                fields=['message_id'],
                condition=~models.Q(message_id=''),
                name='uniq_inbound_message_id',
            ),
        ]

    def __str__(self):
        return f'{self.from_email} → {self.status} ({timezone.localtime(self.created_at):%Y-%m-%d %H:%M})'


class KBCategory(models.Model):
    """Knowledge base article category."""

    name = models.CharField(max_length=100, unique=True)
    description = models.TextField(blank=True)
    sort_order = models.IntegerField(default=0)

    class Meta:
        db_table = 'kb_categories'
        ordering = ['sort_order', 'name']
        verbose_name = 'KB Category'
        verbose_name_plural = 'KB Categories'

    def __str__(self):
        return self.name


class KBArticle(models.Model):
    """Internal knowledge base article."""

    ARTICLE_TYPE_CHOICES = [
        ('troubleshooting', 'Troubleshooting'),
        ('how_to', 'How-To'),
        ('vendor', 'Vendor Info'),
        ('internal', 'Internal Procedure'),
    ]

    title = models.CharField(max_length=255)
    content = models.TextField()
    category = models.ForeignKey(
        KBCategory,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='articles',
    )
    article_type = models.CharField(max_length=20, choices=ARTICLE_TYPE_CHOICES, default='how_to', db_index=True)
    author = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='kb_articles')
    is_active = models.BooleanField(default=True, db_index=True)
    is_restricted = models.BooleanField(
        default=False,
        help_text='Restricted articles are visible only to users with can_view_restricted_kb.',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'kb_articles'
        ordering = ['-updated_at']
        indexes = [
            models.Index(fields=['category', 'is_active']),
            models.Index(fields=['article_type', 'is_active']),
        ]

    def __str__(self):
        return self.title


class TicketQueue(models.Model):
    """Saved, filterable ticket views. owner=None means system queue (visible to all)."""

    SORT_DIRECTION_CHOICES = [('asc', 'Ascending'), ('desc', 'Descending')]

    name = models.CharField(max_length=100)
    owner = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='queues',
        help_text='Leave blank for a system queue visible to all users.',
    )
    filter_criteria = models.JSONField(
        default=dict,
        blank=True,
        help_text='Keys: status (list), assigned_to (int), help_topic (int), sla_plan (int), overdue (bool), client (int)',
    )
    sort_field = models.CharField(max_length=50, default='created_at')
    sort_direction = models.CharField(max_length=4, choices=SORT_DIRECTION_CHOICES, default='desc')
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'ticket_queues'
        ordering = ['name']

    def __str__(self):
        return self.name

    @property
    def is_system_queue(self):
        return self.owner is None


class CustomField(models.Model):
    """Admin-defined extra fields for Tickets or Work Orders."""

    FIELD_TYPE_CHOICES = [
        ('text', 'Text (single line)'),
        ('textarea', 'Text Area (multi-line)'),
        ('select', 'Dropdown Select'),
        ('checkbox', 'Checkbox (yes/no)'),
        ('date', 'Date'),
    ]

    APPLIES_TO_CHOICES = [
        ('ticket', 'Tickets'),
        ('workorder', 'Work Orders'),
        ('both', 'Both'),
    ]

    label = models.CharField(max_length=100)
    field_type = models.CharField(max_length=20, choices=FIELD_TYPE_CHOICES, default='text')
    applies_to = models.CharField(max_length=10, choices=APPLIES_TO_CHOICES, default='ticket')
    is_required = models.BooleanField(default=False)
    help_text = models.CharField(max_length=255, blank=True)
    sort_order = models.IntegerField(default=0)
    is_active = models.BooleanField(default=True)

    # Optional scope — if set, field only appears when this topic/type is selected
    scoped_to_help_topic = models.ForeignKey(
        HelpTopic,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='custom_fields',
        help_text='Only show on tickets with this help topic. Leave blank for all tickets.',
    )
    scoped_to_repair_type = models.ForeignKey(
        RepairType,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='custom_fields',
        help_text='Only show on work orders with this repair type. Leave blank for all work orders.',
    )

    class Meta:
        db_table = 'custom_fields'
        ordering = ['applies_to', 'sort_order', 'label']

    def __str__(self):
        return f'{self.label} ({self.get_applies_to_display()})'

    def applies_to_tickets(self):
        return self.applies_to in ('ticket', 'both')

    def applies_to_workorders(self):
        return self.applies_to in ('workorder', 'both')


class CustomFieldChoice(models.Model):
    """Options for select-type CustomFields."""

    field = models.ForeignKey(CustomField, on_delete=models.CASCADE, related_name='choices')
    label = models.CharField(max_length=100)
    sort_order = models.IntegerField(default=0)

    class Meta:
        db_table = 'custom_field_choices'
        ordering = ['sort_order', 'label']

    def __str__(self):
        return f'{self.field.label}: {self.label}'


class CustomFieldValue(models.Model):
    """EAV storage — one row per (object, field) pair."""

    content_type = models.ForeignKey(ContentType, on_delete=models.CASCADE)
    object_id = models.PositiveIntegerField()
    content_object = GenericForeignKey('content_type', 'object_id')

    field = models.ForeignKey(CustomField, on_delete=models.CASCADE, related_name='values')
    value = models.TextField(blank=True)

    class Meta:
        db_table = 'custom_field_values'
        unique_together = [('content_type', 'object_id', 'field')]
        indexes = [
            models.Index(fields=['content_type', 'object_id']),
        ]

    def __str__(self):
        return f'{self.field.label}={self.value}'


# --- Audit Log Registration ---
from auditlog.registry import auditlog
auditlog.register(Ticket)
auditlog.register(TicketReply)
auditlog.register(WorkOrder)
auditlog.register(WorkOrderNote)


from django.db.models.signals import post_save
from django.dispatch import receiver

@receiver(post_save, sender=WorkOrder)
def create_invoice_for_new_work_order(sender, instance, created, **kwargs):
    if created:
        Invoice.objects.get_or_create(work_order=instance)
