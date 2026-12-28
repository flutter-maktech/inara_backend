"""
RoleMatrixService — Business logic for Role Matrix, Invitations, and Permissions.

CRITICAL SECURITY FEATURE:
- Admin can invite team members via email
- Admin can control visibility matrix for Manager/Instructor
- Admin can add/edit/delete permission rules
- Terms & Conditions management
"""

from datetime import datetime, timezone, timedelta
from typing import Optional, List, Dict, Any
from io import BytesIO
import secrets
import bcrypt

import pandas as pd
from fastapi import HTTPException, status

from app.db.db_client import prisma
from app.models.roleMatrix_model import (
    InviteTeamMember,
    InvitationResponse,
    InvitationListResponse,
    AcceptInvitationRequest,
    PermissionRuleCreate,
    PermissionRuleUpdate,
    PermissionRuleResponse,
    VisibilityMatrixResponse,
    TermsConditionCreate,
    TermsConditionUpdate,
    TermsConditionResponse,
    RoleActionPermissions,
    ActionPermissionsResponse,
)
from prisma.enums import UserRole, InstructorType, InvitationStatus, VisibilityStatus
from app.core.branding import (
    BRAND_BORDER,
    BRAND_CREAM,
    BRAND_CREAM_SOFT,
    BRAND_MUTED,
    BRAND_PRIMARY,
    BRAND_TEXT,
    STUDIO_ADDRESS,
    STUDIO_NAME,
    STUDIO_PHONE,
    render_branded_email,
    resolve_public_base_url,
)
from app.core.dob_utils import validate_dob
from app.core.email import send_email  # Import email function
from app.core.config import settings
from app.core.user_lookup import find_user_by_email_ci

# Dashboard sign-in page — where new team members log in after accepting.
# Sourced from settings.DASHBOARD_LOGIN_URL (.env) — see app/core/config.py.


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _hash_password(password: str) -> str:
    """Hash password using bcrypt"""
    return bcrypt.hashpw(password.encode('utf-8'), bcrypt.gensalt()).decode('utf-8')


def _format_role_label(role: str) -> str:
    """Convert raw enum value to clean display label, e.g. 'ADMIN' → 'Admin'"""
    mapping = {
        "ADMIN": "Admin",
        "MANAGER": "Manager",
        "INSTRUCTOR": "Instructor",
        "USER": "User",
    }
    role_str = role.value if hasattr(role, "value") else str(role)
    return mapping.get(role_str.upper(), role_str.capitalize())


def _force_https(url: str) -> str:
    """
    Ensure a URL always uses HTTPS.

    When FastAPI runs behind an HTTPS reverse-proxy (nginx, Caddy, AWS ALB …)
    request.base_url is often reported as http:// because the TLS termination
    happens upstream.  Normalising here guarantees every URL we embed in email
    templates uses HTTPS and never triggers Mixed-Content browser errors.
    """
    if url.startswith("http://"):
        url = "https://" + url[len("http://"):]
    return url


def _role_article(role_label: str) -> str:
    """Return 'an' before vowel-led roles like Instructor/Admin, else 'a'."""
    return "an" if role_label and role_label[0].lower() in "aeiou" else "a"


def _send_invitation_email(
    email_to: str,
    invite_token: str,
    inviter_name: str,
    role: str,
    base_url: str,
) -> bool:
    """
    Send an Inara-branded invitation email to a new team member or Lead Instructor.
    """
    subject = f"Team Invitation — Join {STUDIO_NAME}"

    safe_base_url = resolve_public_base_url(_force_https(base_url.rstrip("/")))
    accept_url = f"{safe_base_url}/api/v1/role-matrix/invitations/accept-form?token={invite_token}"

    role_label = _format_role_label(role)
    article = _role_article(role_label)

    body_html = f"""
      <p style="margin:0 0 12px;font-size:20px;font-weight:600;color:{BRAND_TEXT};">
        Hello,
      </p>
      <p style="margin:0 0 18px;font-size:15px;color:#4f433c;line-height:1.65;">
        You are invited to join <strong>{STUDIO_NAME}</strong> as {article}
        <strong style="color:{BRAND_PRIMARY};">{role_label}</strong>.
      </p>

      <p style="margin:0 0 22px;font-size:15px;color:#4f433c;line-height:1.65;">
        Please click the button below to accept your invitation and set up your portal account:
      </p>

      <!-- CTA BUTTON -->
      <table cellpadding="0" cellspacing="0" style="margin:24px 0;">
        <tr>
          <td style="border-radius:8px;background-color:{BRAND_PRIMARY};">
            <a href="{accept_url}"
               style="display:inline-block;padding:14px 34px;color:#ffffff;font-size:15px;font-weight:600;text-decoration:none;border-radius:8px;letter-spacing:0.2px;">
              Accept Invitation &rarr;
            </a>
          </td>
        </tr>
      </table>

      <hr style="border:none;border-top:1px solid {BRAND_BORDER};margin:26px 0;" />

      <p style="margin:0 0 8px;font-size:13px;color:{BRAND_MUTED};">If the button above does not work, copy and paste this link into your browser:</p>
      <p style="margin:0 0 22px;font-size:12px;color:{BRAND_PRIMARY};word-break:break-all;background:{BRAND_CREAM_SOFT};padding:12px 16px;border-radius:6px;border-left:3px solid {BRAND_PRIMARY};">
        {accept_url}
      </p>

      <!-- EXPIRY NOTICE -->
      <table cellpadding="0" cellspacing="0" width="100%">
        <tr>
          <td style="background:{BRAND_CREAM};border-left:4px solid {BRAND_PRIMARY};padding:12px 16px;border-radius:0 6px 6px 0;">
            <p style="margin:0;font-size:13px;color:{BRAND_TEXT};">
              <strong>Note:</strong> This invitation link is valid for 7 days.
            </p>
          </td>
        </tr>
      </table>
    """

    html_content = render_branded_email(
        title=f"Invitation to join {STUDIO_NAME}",
        subtitle=f"{role_label} Portal Invitation",
        body_html=body_html,
        footer_note="If you did not expect this invitation, you can safely ignore this email.",
        base_url=safe_base_url,
    )

    text_content = (
        f"Hello,\n\n"
        f"You are invited to join {STUDIO_NAME} as {article} {role_label}.\n\n"
        f"Accept your invitation here:\n{accept_url}\n\n"
        f"This invitation link is valid for 7 days.\n\n"
        f"{STUDIO_NAME} | {STUDIO_ADDRESS} | {STUDIO_PHONE}\n"
        f"If you did not expect this invitation, you can safely ignore this email."
    )

    return send_email(email_to, subject, html_content, text_content)


DEFAULT_SIDEBAR_MODULES = [
    {"moduleName": "Dashboard",          "adminAccess": "VISIBLE", "managerAccess": "VISIBLE", "instructorAccess": "HIDDEN",  "displayOrder": 1},
    {"moduleName": "Classes",            "adminAccess": "VISIBLE", "managerAccess": "VISIBLE", "instructorAccess": "VISIBLE", "displayOrder": 2},
    {"moduleName": "Courses",            "adminAccess": "VISIBLE", "managerAccess": "VISIBLE", "instructorAccess": "VISIBLE", "displayOrder": 3},
    {"moduleName": "Members",            "adminAccess": "VISIBLE", "managerAccess": "VISIBLE", "instructorAccess": "VISIBLE", "displayOrder": 4},
    {"moduleName": "Instructors",        "adminAccess": "VISIBLE", "managerAccess": "VISIBLE", "instructorAccess": "HIDDEN",  "displayOrder": 5},
    {"moduleName": "Managers",           "adminAccess": "VISIBLE", "managerAccess": "HIDDEN",  "instructorAccess": "HIDDEN",  "displayOrder": 6},
    {"moduleName": "Membership",         "adminAccess": "VISIBLE", "managerAccess": "VISIBLE", "instructorAccess": "HIDDEN",  "displayOrder": 7},
    {"moduleName": "Packages",           "adminAccess": "VISIBLE", "managerAccess": "VISIBLE", "instructorAccess": "HIDDEN",  "displayOrder": 8},
    {"moduleName": "Store",              "adminAccess": "VISIBLE", "managerAccess": "VISIBLE", "instructorAccess": "HIDDEN",  "displayOrder": 9},
    {"moduleName": "Order",              "adminAccess": "VISIBLE", "managerAccess": "VISIBLE", "instructorAccess": "HIDDEN",  "displayOrder": 10},
    {"moduleName": "News",               "adminAccess": "VISIBLE", "managerAccess": "VISIBLE", "instructorAccess": "HIDDEN",  "displayOrder": 11},
    {"moduleName": "About Us",           "adminAccess": "VISIBLE", "managerAccess": "VISIBLE", "instructorAccess": "HIDDEN",  "displayOrder": 12},
    {"moduleName": "Role Matrix",        "adminAccess": "VISIBLE", "managerAccess": "HIDDEN",  "instructorAccess": "HIDDEN",  "displayOrder": 13},
    {"moduleName": "Terms & Conditions", "adminAccess": "VISIBLE", "managerAccess": "VISIBLE", "instructorAccess": "HIDDEN",  "displayOrder": 14},
    {"moduleName": "Privacy Policy",     "adminAccess": "VISIBLE", "managerAccess": "VISIBLE", "instructorAccess": "HIDDEN",  "displayOrder": 15},
    {"moduleName": "FAQ",                "adminAccess": "VISIBLE", "managerAccess": "VISIBLE", "instructorAccess": "HIDDEN",  "displayOrder": 16},
]


class RoleMatrixService:
    """
    Enterprise-grade Role Matrix service.
    
    SECURITY DESIGN:
    - Only ADMIN can access these endpoints
    - Email invitations with secure tokens
    - Invitation expiry (7 days)
    - One-time use tokens
    """
    
    # ─────────────────────────────────────────
    # HELPER: Admin-only guard
    # ─────────────────────────────────────────
    
    @staticmethod
    async def _require_admin(user_id: str) -> None:
        """Only ADMIN can access Role Matrix features"""
        user = await prisma.user.find_unique(where={"id": user_id})
        if not user or user.role != UserRole.ADMIN:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Admin access required"
            )
    
    # ═════════════════════════════════════════════════════════════════
    # INVITATION SYSTEM (Most Important)
    # ═════════════════════════════════════════════════════════════════
    
    @staticmethod
    async def invite_team_member(
        data: InviteTeamMember,
        invited_by_user_id: str,
        base_url: str,
    ) -> InvitationResponse:
        """
        Invite a new team member by email.
        Generates secure token and sends email invitation.
        
        CRITICAL: This is the PRIMARY way to add Admin/Manager/Instructor users.
        """
        await RoleMatrixService._require_admin(invited_by_user_id)
        
        # Validate role (only ADMIN, MANAGER, INSTRUCTOR can be invited)
        if data.role not in [UserRole.ADMIN, UserRole.MANAGER, UserRole.INSTRUCTOR]:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Can only invite ADMIN, MANAGER, or INSTRUCTOR roles"
            )
        
        clean_email = str(data.email).strip().lower()

        # Check if user already exists (case-insensitive)
        active_user, _ = await find_user_by_email_ci(prisma, clean_email)
        if active_user:
            active_role = str(getattr(active_user, "role", "USER") or "USER").lower()
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"An active {active_role} account with email {clean_email} already exists"
            )
            # If user exists only as inactive (e.g. deleted/deactivated instructor),
            # allow sending a re-invitation!

        # Cancel any previous PENDING invitations for this email so a fresh one can be sent
        find_invites = getattr(prisma.invitation, "find_many", None)
        if callable(find_invites):
            old_pending_invites = await find_invites(
                where={
                    "email": {"equals": clean_email, "mode": "insensitive"},
                    "status": InvitationStatus.PENDING,
                }
            )
        else:
            old_pending_invites = []
        for old_inv in old_pending_invites:
            await prisma.invitation.update(
                where={"id": old_inv.id},
                data={"status": InvitationStatus.CANCELLED}
            )
        
        # Generate secure invite token
        invite_token = secrets.token_urlsafe(32)
        
        # Create invitation (expires in 7 days)
        invitation = await prisma.invitation.create(
            data={
                "email": clean_email,
                "role": data.role,
                "inviteToken": invite_token,
                "invitedBy": invited_by_user_id,
                "expiresAt": _now_utc() + timedelta(days=7),
                "status": InvitationStatus.PENDING
            }
        )
        
        # Get inviter info
        inviter = await prisma.user.find_unique(where={"id": invited_by_user_id})
        
        # ═══════════════════════════════════════════════════════════════
        # Actually send the invitation email!
        # ═══════════════════════════════════════════════════════════════
        email_sent = _send_invitation_email(
            email_to=clean_email,
            invite_token=invite_token,
            inviter_name=inviter.name if inviter else "Admin",
            role=_format_role_label(data.role),
            base_url=base_url,
        )
        
        if not email_sent:
            print(f"⚠️  WARNING: Failed to send invitation email to {data.email}")
            # We don't fail the request, but log the warning
            # The invitation is still created and can be resent manually if needed
        else:
            print(f" Invitation email sent successfully to {data.email}")
        
        return InvitationResponse(
            id=invitation.id,
            email=invitation.email,
            role=invitation.role,
            status=invitation.status,
            inviteToken=invitation.inviteToken,
            invitedBy=invitation.invitedBy,
            invitedByName=inviter.name if inviter else None,
            expiresAt=invitation.expiresAt,
            acceptedAt=invitation.acceptedAt,
            createdAt=invitation.createdAt
        )
    
    @staticmethod
    async def get_all_invitations(
        admin_user_id: str,
        page: int = 1,
        page_size: int = 10,
        status_filter: Optional[str] = None
    ) -> InvitationListResponse:
        """Get all invitations with pagination"""
        await RoleMatrixService._require_admin(admin_user_id)
        
        where_clause: Dict[str, Any] = {}
        if status_filter:
            where_clause["status"] = status_filter
        
        total = await prisma.invitation.count(where=where_clause)
        skip = (page - 1) * page_size
        total_pages = max(1, (total + page_size - 1) // page_size)
        
        invitations = await prisma.invitation.find_many(
            where=where_clause,
            skip=skip,
            take=page_size,
            order={"createdAt": "desc"},
            include={"invitedByUser": True}
        )
        
        invitation_responses = []
        for inv in invitations:
            invitation_responses.append(
                InvitationResponse(
                    id=inv.id,
                    email=inv.email,
                    role=inv.role,
                    status=inv.status,
                    inviteToken=inv.inviteToken,
                    invitedBy=inv.invitedBy,
                    invitedByName=inv.invitedByUser.name if inv.invitedByUser else None,
                    expiresAt=inv.expiresAt,
                    acceptedAt=inv.acceptedAt,
                    createdAt=inv.createdAt
                )
            )
        
        return InvitationListResponse(
            invitations=invitation_responses,
            total=total,
            page=page,
            pageSize=page_size,
            totalPages=total_pages
        )
    
    @staticmethod
    async def resend_invitation(
        invitation_id: str,
        admin_user_id: str,
        base_url: str,
    ) -> InvitationResponse:
        """
        Resend invitation email.
        Useful if email failed to send or user didn't receive it.
        """
        await RoleMatrixService._require_admin(admin_user_id)
        
        invitation = await prisma.invitation.find_unique(
            where={"id": invitation_id},
            include={"invitedByUser": True}
        )
        
        if not invitation:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Invitation not found"
            )
        
        if invitation.status != InvitationStatus.PENDING:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Can only resend pending invitations"
            )
        
        if invitation.expiresAt < _now_utc():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invitation has expired. Please create a new one."
            )
        
        # Resend email
        email_sent = _send_invitation_email(
            email_to=invitation.email,
            invite_token=invitation.inviteToken,
            inviter_name=invitation.invitedByUser.name if invitation.invitedByUser else "Admin",
            role=_format_role_label(invitation.role),
            base_url=base_url,
        )
        
        if not email_sent:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Failed to send invitation email. Please check SMTP configuration."
            )
        
        print(f" Invitation email resent successfully to {invitation.email}")
        
        return InvitationResponse(
            id=invitation.id,
            email=invitation.email,
            role=invitation.role,
            status=invitation.status,
            inviteToken=invitation.inviteToken,
            invitedBy=invitation.invitedBy,
            invitedByName=invitation.invitedByUser.name if invitation.invitedByUser else None,
            expiresAt=invitation.expiresAt,
            acceptedAt=invitation.acceptedAt,
            createdAt=invitation.createdAt
        )
    
    @staticmethod
    async def accept_invitation(data: AcceptInvitationRequest) -> dict:
        """
        Accept invitation and create user account.
        PUBLIC endpoint (no auth required) - secured by token.
        """
        # Find invitation by token
        invitation = await prisma.invitation.find_unique(
            where={"inviteToken": data.inviteToken}
        )
        
        if not invitation:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Invalid invitation token"
            )
        
        # Check if already accepted
        if invitation.status != InvitationStatus.PENDING:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Invitation already {invitation.status.lower()}"
            )
        
        # Check if expired
        if invitation.expiresAt < _now_utc():
            # Mark as expired
            await prisma.invitation.update(
                where={"id": invitation.id},
                data={"status": InvitationStatus.EXPIRED}
            )
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invitation has expired"
            )
        
        try:
            validated_dob = validate_dob(
                data.dateOfBirth, require_year=True, min_age_years=18
            )
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(exc),
            )

        clean_email = str(invitation.email).strip().lower()

        # Check if user already exists (case-insensitive)
        active_user, existing_user = await find_user_by_email_ci(prisma, clean_email)
        password_hash = _hash_password(data.password)

        if active_user:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="An active user already exists with this email"
            )

        user_fields: Dict[str, Any] = {
            "email": clean_email,
            "passwordHash": password_hash,
            "name": data.name.strip(),
            "phone": data.phone.strip() if data.phone else None,
            "dateOfBirth": validated_dob,
            "role": invitation.role,
            "isActive": True,
            "isVerified": True,
        }
        if invitation.role == UserRole.INSTRUCTOR:
            user_fields["instructorType"] = InstructorType.LEAD

        if existing_user:
            # Reactivate previously deleted/inactive account cleanly with no stale fields
            user_fields.update({
                "bio": None,
                "speciality": None,
                "avatar": None,
                "address": None,
                "gender": None,
                "provider": None,
                "providerId": None,
                "lastLoginAt": None,
            })
            if invitation.role != UserRole.INSTRUCTOR:
                user_fields["instructorType"] = InstructorType.LEAD
            user = await prisma.user.update(
                where={"id": existing_user.id},
                data=user_fields,
            )
        else:
            # Create user account
            user = await prisma.user.create(data=user_fields)
        
        # Mark invitation as accepted
        await prisma.invitation.update(
            where={"id": invitation.id},
            data={
                "status": InvitationStatus.ACCEPTED,
                "acceptedAt": _now_utc()
            }
        )
        
        return {
            "message": "Invitation accepted successfully. You can now log in.",
            "userId": user.id,
            "email": user.email,
            "role": user.role,
            "name": user.name,
            "loginUrl": settings.DASHBOARD_LOGIN_URL,
        }
    
    @staticmethod
    async def cancel_invitation(
        invitation_id: str,
        admin_user_id: str
    ) -> dict:
        """Cancel a pending invitation"""
        await RoleMatrixService._require_admin(admin_user_id)
        
        invitation = await prisma.invitation.find_unique(where={"id": invitation_id})
        if not invitation:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Invitation not found"
            )
        
        if invitation.status != InvitationStatus.PENDING:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Can only cancel pending invitations"
            )
        
        await prisma.invitation.update(
            where={"id": invitation_id},
            data={"status": InvitationStatus.CANCELLED}
        )
        
        return {"message": "Invitation cancelled successfully"}
    
    # ═════════════════════════════════════════════════════════════════
    # PERMISSION RULES (Visibility Matrix)
    # ═════════════════════════════════════════════════════════════════
    
    @staticmethod
    async def create_permission_rule(
        data: PermissionRuleCreate,
        admin_user_id: str
    ) -> PermissionRuleResponse:
        """Create a new permission rule (Add New Rule)"""
        await RoleMatrixService._require_admin(admin_user_id)
        
        # Check if module already has a rule
        existing = await prisma.permissionrule.find_unique(
            where={"moduleName": data.moduleName}
        )
        if existing:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Rule already exists for module: {data.moduleName}"
            )
        
        rule = await prisma.permissionrule.create(
            data=data.model_dump()
        )
        
        return PermissionRuleResponse(**rule.model_dump())
    
    @staticmethod
    async def get_visibility_matrix(
        user_id: str
    ) -> VisibilityMatrixResponse:
        """Get complete visibility matrix. Accessible by all authenticated staff to determine permissions."""
        user = await prisma.user.find_unique(where={"id": user_id})
        if not user or user.role not in [UserRole.ADMIN, UserRole.MANAGER, UserRole.INSTRUCTOR]:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Staff access required"
            )
        
        # Ensure all 16 default sidebar modules exist in the database with real IDs
        existing_rules = await prisma.permissionrule.find_many()
        existing_names = {r.moduleName.lower(): r for r in existing_rules}

        for default_rule in DEFAULT_SIDEBAR_MODULES:
            mod_key = default_rule["moduleName"].lower()
            already_exists = mod_key in existing_names or (mod_key == "order" and "orders" in existing_names)
            if not already_exists:
                await prisma.permissionrule.create(data=default_rule)
        
        rules = await prisma.permissionrule.find_many(
            order={"displayOrder": "asc"}
        )
        
        rule_responses = [
            PermissionRuleResponse(**rule.model_dump())
            for rule in rules
        ]
        
        return VisibilityMatrixResponse(
            rules=rule_responses,
            total=len(rules)
        )
    
    @staticmethod
    async def update_permission_rule(
        rule_id: str,
        data: PermissionRuleUpdate,
        admin_user_id: str
    ) -> PermissionRuleResponse:
        """Update permission rule (Edit Matrix - toggle visibility)"""
        await RoleMatrixService._require_admin(admin_user_id)
        
        rule = await prisma.permissionrule.find_unique(where={"id": rule_id})
        if not rule:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Permission rule not found"
            )
        
        update_data = data.model_dump(exclude_unset=True)
        if not update_data:
            return PermissionRuleResponse(**rule.model_dump())
        
        updated_rule = await prisma.permissionrule.update(
            where={"id": rule_id},
            data=update_data
        )

        # Synchronize any alias rules in DB so legacy rows never conflict
        alias_groups = [
            {"dashboard", "dashboard/overview", "financial reporting", "overview"},
            {"classes & courses", "classes", "courses"},
            {"member database", "members"},
            {"instructor directory", "instructors"},
        ]
        target_mod = (rule.moduleName or "").lower().strip()
        for group in alias_groups:
            if target_mod in group:
                try:
                    all_rules = await prisma.permissionrule.find_many()
                    for r in all_rules:
                        if r.id != rule_id and (r.moduleName or "").lower().strip() in group:
                            await prisma.permissionrule.update(
                                where={"id": r.id},
                                data=update_data
                            )
                except Exception:
                    pass
                break
        
        return PermissionRuleResponse(**updated_rule.model_dump())
    
    @staticmethod
    async def delete_permission_rule(
        rule_id: str,
        admin_user_id: str
    ) -> dict:
        """Delete permission rule"""
        await RoleMatrixService._require_admin(admin_user_id)
        
        rule = await prisma.permissionrule.find_unique(where={"id": rule_id})
        if not rule:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Permission rule not found"
            )
        
        await prisma.permissionrule.delete(where={"id": rule_id})
        
        return {"message": "Permission rule deleted successfully"}
    
    @staticmethod
    async def export_visibility_matrix(
        admin_user_id: str
    ) -> BytesIO:
        """Export visibility matrix to Excel"""
        await RoleMatrixService._require_admin(admin_user_id)
        
        rules = await prisma.permissionrule.find_many(
            order={"displayOrder": "asc"}
        )
        
        export_data = []
        for rule in rules:
            export_data.append({
                "Module / Page": rule.moduleName,
                "Admin": rule.adminAccess,
                "Manager": rule.managerAccess,
                "Instructor": rule.instructorAccess,
                "Display Order": rule.displayOrder
            })
        
        df = pd.DataFrame(export_data)
        output = BytesIO()
        with pd.ExcelWriter(output, engine="openpyxl") as writer:
            df.to_excel(writer, sheet_name="Visibility Matrix", index=False)
            worksheet = writer.sheets["Visibility Matrix"]
            for idx, col in enumerate(df.columns):
                max_len = max(df[col].astype(str).apply(len).max(), len(col)) + 2
                worksheet.column_dimensions[chr(65 + idx)].width = min(max_len, 50)
        output.seek(0)
        return output
    
    # ═════════════════════════════════════════════════════════════════
    # ACTION PERMISSIONS
    # ═════════════════════════════════════════════════════════════════
    
    @staticmethod
    async def get_action_permissions() -> ActionPermissionsResponse:
        """
        Get action permissions per role.
        These are HARDCODED per UI requirements and don't change.
        """
        return ActionPermissionsResponse(
            admin=RoleActionPermissions(
                role="Admin",
                description="Full system control and configuration.",
                permissions=[
                    "View Everything",
                    "Create & Delete Data",
                    "Modify System Settings",
                    "Manage Permissions"
                ]
            ),
            manager=RoleActionPermissions(
                role="Manager",
                description="Operations focused, restricted analytics.",
                permissions=[
                    "Manage Classes/Courses",
                    "Create Members",
                    "Edit Instructor Bio",
                    "View Operational Data"
                ]
            ),
            instructor=RoleActionPermissions(
                role="Instructor",
                description="ReadOnly access for schedules and attendance.",
                permissions=[
                    "View Class Schedule",
                    "See Course Rosters",
                    "View Member Names",
                    "Edit just her profile"
                ]
            )
        )
    
    # ═════════════════════════════════════════════════════════════════
    # TERMS & CONDITIONS
    # ═════════════════════════════════════════════════════════════════
    
    @staticmethod
    async def create_terms_condition(
        data: TermsConditionCreate,
        admin_user_id: str
    ) -> TermsConditionResponse:
        """Create Terms & Conditions"""
        await RoleMatrixService._require_admin(admin_user_id)
        
        # Deactivate all previous versions
        await prisma.termscondition.update_many(
            where={"isActive": True},
            data={"isActive": False}
        )
        
        # Create new version
        terms = await prisma.termscondition.create(
            data={
                **data.model_dump(),
                "isActive": True
            }
        )
        
        return TermsConditionResponse(**terms.model_dump())
    
    @staticmethod
    async def get_terms_condition() -> TermsConditionResponse:
        """Get active Terms & Conditions (PUBLIC - no auth required)"""
        terms = await prisma.termscondition.find_first(
            where={"isActive": True},
            order={"createdAt": "desc"}
        )
        
        if not terms:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Terms & Conditions not found"
            )
        
        return TermsConditionResponse(**terms.model_dump())
    
    @staticmethod
    async def update_terms_condition(
        terms_id: str,
        data: TermsConditionUpdate,
        admin_user_id: str
    ) -> TermsConditionResponse:
        """Update Terms & Conditions"""
        await RoleMatrixService._require_admin(admin_user_id)
        
        terms = await prisma.termscondition.find_unique(where={"id": terms_id})
        if not terms:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Terms & Conditions not found"
            )
        
        update_data = data.model_dump(exclude_unset=True)
        if not update_data:
            return TermsConditionResponse(**terms.model_dump())
        
        updated_terms = await prisma.termscondition.update(
            where={"id": terms_id},
            data=update_data
        )
        
        return TermsConditionResponse(**updated_terms.model_dump())