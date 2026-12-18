"""
Organization Service - Business logic for organization management.
"""
import secrets
from typing import List, Optional
from sqlalchemy.orm import Session

from app.repositories.organization_repository import OrganizationRepository
from app.schemas.organization import (
    OrganizationCreate,
    OrganizationUpdate,
    OrganizationResponse,
    OrganizationListResponse,
    CameraStatus,
    CameraStatusListResponse,
)
from app.core.logging import app_logger as logger
from app.core.exceptions import DuplicateException, NotFoundException
from app.tasks.sync_tasks import sync_org_create, sync_org_update, sync_org_delete


class OrganizationService:
    """Service for organization business logic."""

    def __init__(self, db: Session):
        self.db = db
        self.repo = OrganizationRepository(db)

    def _generate_token(self) -> str:
        """Generate a unique API token for organization."""
        return secrets.token_hex(32)  # 64 character hex string

    def create_organization(self, data: OrganizationCreate) -> OrganizationResponse:
        """Create a new organization with auto-generated token."""
        # Check if code already exists
        existing = self.repo.get_by_code(data.code)
        if existing:
            raise DuplicateException("Organization", "code", data.code)

        org_dict = data.model_dump()
        # Generate unique token for the organization
        org_dict['token'] = self._generate_token()
        org = self.repo.create(org_dict)

        logger.info(f"Organization created: {org.id} - {org.name} with token")

        # Queue async sync to external server
        sync_org_create.delay(org.id, org.name, org.token)

        return self._to_response(org)

    def regenerate_token(self, org_id: int) -> OrganizationResponse:
        """Regenerate API token for an organization."""
        org = self.repo.get_by_id(org_id)
        if org is None:
            raise NotFoundException("Organization", org_id)

        new_token = self._generate_token()
        org = self.repo.update(org_id, {'token': new_token})

        logger.info(f"Token regenerated for organization: {org_id}")
        return self._to_response(org)

    def get_organization(self, org_id: int) -> OrganizationResponse:
        """Get organization by ID."""
        result = self.repo.get_with_stats(org_id)
        if result is None:
            raise NotFoundException("Organization", org_id)

        return self._to_response(
            result["organization"],
            camera_count=result["camera_count"],
            detection_count=result["detection_count"]
        )

    def get_all_organizations(self, skip: int = 0, limit: int = 100) -> OrganizationListResponse:
        """Get all organizations with pagination."""
        organizations = self.repo.get_all(skip=skip, limit=limit)
        total = self.repo.count()

        return OrganizationListResponse(
            organizations=[self._to_response(org) for org in organizations],
            total=total
        )

    def update_organization(self, org_id: int, data: OrganizationUpdate) -> OrganizationResponse:
        """Update an organization."""
        update_dict = data.model_dump(exclude_unset=True)
        if not update_dict:
            result = self.repo.get_with_stats(org_id)
            if result is None:
                raise NotFoundException("Organization", org_id)
            return self._to_response(result["organization"])

        org = self.repo.update(org_id, update_dict)
        if org is None:
            raise NotFoundException("Organization", org_id)

        logger.info(f"Organization updated: {org_id}")

        # Queue async sync to external server
        sync_org_update.delay(
            org.id,
            org.external_org_id or "",
            org.name,
            org.token,
            update_dict,
        )

        return self._to_response(org)

    def delete_organization(self, org_id: int) -> bool:
        """Delete an organization."""
        org = self.repo.get_by_id(org_id)
        if org is None:
            raise NotFoundException("Organization", org_id)

        # Queue async sync delete to external server
        sync_org_delete.delay(org.id, org.external_org_id or "")

        success = self.repo.delete(org_id)
        if not success:
            raise NotFoundException("Organization", org_id)

        logger.info(f"Organization deleted: {org_id}")
        return True

    def search_organizations(self, query: str, skip: int = 0, limit: int = 100) -> OrganizationListResponse:
        """Search organizations."""
        organizations = self.repo.search(query, skip=skip, limit=limit)
        return OrganizationListResponse(
            organizations=[self._to_response(org) for org in organizations],
            total=len(organizations)
        )

    def get_camera_status(self, org_id: int) -> CameraStatusListResponse:
        """Get online/offline status for every camera in an organization."""
        from sqlalchemy import func
        from app.models.anpr_detection import AnprDetection
        from datetime import datetime, timezone, timedelta

        org = self.repo.get_by_id(org_id)
        if org is None:
            raise NotFoundException("Organization", org_id)

        # Query last detection time per camera for this org
        rows = (
            self.db.query(
                AnprDetection.camera_id,
                func.max(AnprDetection.camera_name).label("camera_name"),
                func.max(AnprDetection.created_at).label("last_active_at"),
            )
            .filter(
                AnprDetection.organization_id == org_id,
                AnprDetection.is_deleted == False,
            )
            .group_by(AnprDetection.camera_id)
            .all()
        )

        threshold = timedelta(hours=24)
        cameras = []
        online_count = 0

        for row in rows:
            last_active = row.last_active_at
            if last_active:
                if last_active.tzinfo is not None:
                    now = datetime.now(timezone.utc)
                else:
                    now = datetime.utcnow()
                is_online = (now - last_active) <= threshold
            else:
                is_online = False

            if is_online:
                online_count += 1

            cameras.append(
                CameraStatus(
                    camera_id=row.camera_id,
                    camera_name=row.camera_name,
                    is_online=is_online,
                    last_active_at=last_active,
                )
            )

        # Sort: offline first, then online; within each group alphabetically
        cameras.sort(key=lambda c: (c.is_online, c.camera_id))

        return CameraStatusListResponse(
            organization_id=org_id,
            organization_name=org.name,
            cameras=cameras,
            total_cameras=len(cameras),
            online_count=online_count,
            offline_count=len(cameras) - online_count,
        )

    def _to_response(
        self,
        org,
        camera_count: int = 0,
        detection_count: int = 0
    ) -> OrganizationResponse:
        """Convert organization model to response."""
        from sqlalchemy import func
        from app.models.anpr_detection import AnprDetection
        from datetime import datetime, timezone, timedelta

        last_active = self.db.query(func.max(AnprDetection.created_at)).filter(
            AnprDetection.organization_id == org.id
        ).scalar()

        is_online = False
        if last_active:
            if last_active.tzinfo is not None:
                now = datetime.now(timezone.utc)
            else:
                now = datetime.utcnow()
            is_online = now - last_active <= timedelta(hours=24)

        return OrganizationResponse(
            id=org.id,
            name=org.name,
            code=org.code,
            location=org.location,
            description=org.description,
            token=org.token,
            email=org.email,
            phone=org.phone,
            address=org.address,
            is_active=org.is_active,
            is_super_admin=org.is_super_admin,
            camera_count=camera_count,
            detection_count=detection_count,
            is_online=is_online,
            last_active_at=last_active,
            created_at=org.created_at,
            updated_at=org.updated_at
        )
