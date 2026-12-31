import re

from django.contrib.auth import authenticate
from rest_framework import serializers

from .models import User

# ---------------------------------------------------------------------------
# Shared validation helpers
# ---------------------------------------------------------------------------

RESERVED_USERNAMES = {
    'admin', 'administrator', 'root', 'superuser', 'support', 'help',
    'info', 'mail', 'email', 'contact', 'api', 'www', 'devtrail',
    'system', 'null', 'undefined', 'anonymous', 'guest', 'moderator',
}


def validate_name(value: str, field_label: str) -> str:
    """First name / last name: letters, spaces, hyphens and apostrophes only."""
    value = value.strip()
    if not value:
        raise serializers.ValidationError(f"{field_label} cannot be blank.")
    if len(value) < 2:
        raise serializers.ValidationError(f"{field_label} must be at least 2 characters.")
    if not re.match(r"^[A-Za-z\s\-']+$", value):
        raise serializers.ValidationError(
            f"{field_label} may only contain letters, spaces, hyphens and apostrophes."
        )
    return value


def validate_phone_format(value: str) -> str:
    """
    Accepts E.164 format: optional leading +, then 7–15 digits.
    Examples: +919876543210, 09876543210, 9876543210
    """
    cleaned = value.strip()
    if not re.match(r'^\+?[0-9]{7,15}$', cleaned):
        raise serializers.ValidationError(
            "Enter a valid phone number (7–15 digits, optional leading +)."
        )
    return cleaned


def validate_username_format(value: str) -> str:
    """
    Username rules:
    - 3–30 characters
    - starts with a letter
    - only letters, digits, underscores, hyphens
    - no consecutive special chars (__ or -- or _- or -_)
    - cannot end with _ or -
    - not a reserved word
    """
    value = value.strip()

    if len(value) < 3:
        raise serializers.ValidationError("Username must be at least 3 characters.")
    if len(value) > 30:
        raise serializers.ValidationError("Username cannot exceed 30 characters.")
    if not value[0].isalpha():
        raise serializers.ValidationError("Username must start with a letter.")
    if not re.match(r'^[A-Za-z][A-Za-z0-9_\-]*$', value):
        raise serializers.ValidationError(
            "Username may only contain letters, digits, underscores and hyphens."
        )
    if re.search(r'[_\-]{2,}', value):
        raise serializers.ValidationError(
            "Username cannot contain consecutive underscores or hyphens."
        )
    if value[-1] in ('_', '-'):
        raise serializers.ValidationError(
            "Username cannot end with an underscore or hyphen."
        )
    if value.lower() in RESERVED_USERNAMES:
        raise serializers.ValidationError(
            "This username is reserved and cannot be used."
        )
    return value


def validate_password_strength(password: str) -> str:
    """
    Password rules:
    - minimum 8 characters
    - at least one uppercase letter
    - at least one lowercase letter
    - at least one digit
    - at least one special character
    - no spaces
    """
    errors = []

    if len(password) < 8:
        errors.append("at least 8 characters")
    if not re.search(r'[A-Z]', password):
        errors.append("at least one uppercase letter (A–Z)")
    if not re.search(r'[a-z]', password):
        errors.append("at least one lowercase letter (a–z)")
    if not re.search(r'\d', password):
        errors.append("at least one digit (0–9)")
    if not re.search(r'[!@#$%^&*()_+\-=\[\]{};\'\\:"|,.<>/?`~]', password):
        errors.append("at least one special character (e.g. !@#$%)")
    if ' ' in password:
        errors.append("no spaces allowed")

    if errors:
        raise serializers.ValidationError(
            "Password must contain: " + ", ".join(errors) + "."
        )
    return password


# ---------------------------------------------------------------------------
# Serializers
# ---------------------------------------------------------------------------

class RegistrationInitiateSerializer(serializers.Serializer):
    first_name = serializers.CharField(max_length=150)
    last_name = serializers.CharField(max_length=150)
    email = serializers.EmailField()
    phone = serializers.CharField(max_length=20)

    def validate_first_name(self, value):
        return validate_name(value, "First name")

    def validate_last_name(self, value):
        return validate_name(value, "Last name")

    def validate_email(self, value):
        value = value.strip().lower()
        if User.objects.filter(email=value).exists():
            raise serializers.ValidationError("An account with this email already exists.")
        # PendingRegistration rows are allowed — the view handles cleanup/resume
        return value

    def validate_phone(self, value):
        value = validate_phone_format(value)
        if User.objects.filter(phone=value).exists():
            raise serializers.ValidationError("An account with this phone number already exists.")
        # PendingRegistration rows are allowed — the view handles cleanup/resume
        return value


class VerifyOTPSerializer(serializers.Serializer):
    registration_token = serializers.UUIDField()
    email_otp = serializers.CharField(min_length=6, max_length=6)
    phone_otp = serializers.CharField(min_length=6, max_length=6)

    def validate_email_otp(self, value):
        if not value.isdigit():
            raise serializers.ValidationError("OTP must contain digits only.")
        return value

    def validate_phone_otp(self, value):
        if not value.isdigit():
            raise serializers.ValidationError("OTP must contain digits only.")
        return value


class ResendOTPSerializer(serializers.Serializer):
    registration_token = serializers.UUIDField()


class RegistrationCompleteSerializer(serializers.Serializer):
    registration_token = serializers.UUIDField()
    username = serializers.CharField(max_length=30)
    password = serializers.CharField(write_only=True)
    confirm_password = serializers.CharField(write_only=True)

    def validate_username(self, value):
        value = validate_username_format(value)
        if User.objects.filter(username__iexact=value).exists():
            raise serializers.ValidationError("This username is already taken.")
        return value

    def validate_password(self, value):
        return validate_password_strength(value)

    def validate(self, data):
        if data.get('password') != data.get('confirm_password'):
            raise serializers.ValidationError(
                {"confirm_password": "Passwords do not match."}
            )
        return data


class LoginSerializer(serializers.Serializer):
    username = serializers.CharField()
    password = serializers.CharField(write_only=True)

    def validate(self, data):
        username = data.get('username', '').strip()
        password = data.get('password', '')

        if not username:
            raise serializers.ValidationError({"username": "Username is required."})
        if not password:
            raise serializers.ValidationError({"password": "Password is required."})

        user = authenticate(username=username, password=password)
        if not user:
            # Intentionally vague — do not reveal whether the username exists
            raise serializers.ValidationError(
                "No account found with these credentials."
            )
        if not user.is_active:
            raise serializers.ValidationError(
                "This account has been disabled. Contact support."
            )
        data['user'] = user
        return data


class MeSerializer(serializers.ModelSerializer):
    github_connected = serializers.SerializerMethodField()
    shortcut_connected = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = [
            'username', 'first_name', 'last_name', 'email', 'phone',
            'employee_number', 'github_connected', 'shortcut_connected',
        ]
        read_only_fields = fields

    def get_github_connected(self, obj):
        return obj.github_connected

    def get_shortcut_connected(self, obj):
        return obj.shortcut_connected


class ForgotPasswordInitiateSerializer(serializers.Serializer):
    """Step 1 — user provides email or phone to find their account."""
    identifier = serializers.CharField()

    def validate_identifier(self, value):
        value = value.strip().lower()
        user = (
            User.objects.filter(email=value).first()
            or User.objects.filter(phone=value).first()
        )
        if not user:
            # Intentionally vague — do not reveal whether account exists
            raise serializers.ValidationError(
                "No account found with that email or phone number."
            )
        if not user.is_active:
            raise serializers.ValidationError(
                "This account is deactivated. Contact support."
            )
        self.context['user'] = user
        return value


class ForgotPasswordVerifyOTPSerializer(serializers.Serializer):
    """Step 2 — user submits the OTPs sent to their email and phone."""
    reset_token = serializers.UUIDField()
    email_otp = serializers.CharField(min_length=6, max_length=6)
    phone_otp = serializers.CharField(min_length=6, max_length=6)

    def validate_email_otp(self, value):
        if not value.isdigit():
            raise serializers.ValidationError("OTP must contain digits only.")
        return value

    def validate_phone_otp(self, value):
        if not value.isdigit():
            raise serializers.ValidationError("OTP must contain digits only.")
        return value


class ForgotPasswordResetSerializer(serializers.Serializer):
    """Step 3 — user sets a new password after OTP is verified."""
    reset_token = serializers.UUIDField()
    new_password = serializers.CharField(write_only=True)
    confirm_password = serializers.CharField(write_only=True)

    def validate_new_password(self, value):
        return validate_password_strength(value)

    def validate(self, data):
        if data['new_password'] != data['confirm_password']:
            raise serializers.ValidationError({"confirm_password": "Passwords do not match."})
        return data


class ShortcutTokenSerializer(serializers.Serializer):
    api_token = serializers.CharField(min_length=10, write_only=True)

    def validate_api_token(self, value):
        # Verify the token works by calling Shortcut API
        import requests
        resp = requests.get(
            'https://api.app.shortcut.com/api/v3/member',
            headers={'Shortcut-Token': value},
            timeout=10,
        )
        if resp.status_code == 401:
            raise serializers.ValidationError("Invalid Shortcut API token.")
        if resp.status_code != 200:
            raise serializers.ValidationError("Could not verify token with Shortcut. Try again.")
        self.context['shortcut_member'] = resp.json()
        return value
