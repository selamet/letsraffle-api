import logging
from typing import Optional, List
from app.models import get_db, User
from sqlalchemy.orm import Session
from app.api.deps import get_current_user_optional, get_current_user
from app.core.client_source import get_client_source
from app.schemas.draw import (
    ManualDrawCreate, ManualDrawResponse,
    DynamicDrawCreate, DynamicDrawResponse,
    DrawPublicInfo, ParticipantJoinRequest,
    DrawDetailResponse, ParticipantDetail, UpdateDrawSchedule,
    DrawListItem, ExclusionCreate, ExclusionItem, ExclusionResponse
)
from fastapi import APIRouter, Depends, HTTPException, status
from app.models.draw import Draw, DrawStatus, DrawType, Participant, Language, DrawResult, DrawExclusion
from app.services import matching
from app.models.device import DeviceParticipant
from app.utils.link_generator import generate_invite_code
from app.utils.draw_date import normalize_and_validate_draw_date
from app.utils.names import public_display_name
from app.core.security import create_participant_token
from app.services.match_service import build_match_result
from app.schemas.draw import MatchResult

logger = logging.getLogger(__name__)

# Joining is public and unverified; a draw cannot grow without bound.
MAX_DRAW_PARTICIPANTS = 200

router = APIRouter()


@router.post("/draws/manual", response_model=ManualDrawResponse, status_code=status.HTTP_201_CREATED)
async def create_manual_draw(
        draw_data: ManualDrawCreate,
        db: Session = Depends(get_db),
        current_user: Optional[User] = Depends(get_current_user_optional),
        source: str = Depends(get_client_source)
):
    """
    Create a manual draw with specified participants.
    This endpoint allows the creation of a manual draw by providing participant details.
    The draw will be processed asynchronously.
    Parameters:
    - draw_data: ManualDrawCreate - The data required to create the manual draw, including
        participant details and requirements for address and phone number.
    - db: Session - The database session dependency.
    - current_user: Optional[User] - The currently authenticated user, if any.
    Returns:
    - ManualDrawResponse: The response containing the draw ID and success message.
    Raises:
    - HTTPException: If there is an error during draw creation or processing.
    """
    try:
        new_draw = Draw(
            creator_id=current_user.id if current_user else None,
            draw_type=DrawType.MANUAL.value,
            status=DrawStatus.IN_PROGRESS.value,
            require_address=draw_data.address_required,
            require_phone=draw_data.phone_number_required,
            draw_date=None,
            language=draw_data.language,
            source=source
        )
        db.add(new_draw)
        db.flush()

        participants_data = [
            Participant(
                draw_id=new_draw.id,
                first_name=p.first_name,
                last_name=p.last_name,
                email=p.email,
                address=p.address,
                phone=p.phone,
                source=source
            )
            for p in draw_data.participants
        ]
        db.add_all(participants_data)
        db.flush()
        _add_exclusions(db, new_draw.id, [
            (participants_data[a].id, participants_data[b].id) for a, b in draw_data.exclusions
        ])
        db.commit()

        from app.tasks.draw import process_draw
        process_draw.delay(new_draw.id)

        logger.info(f"Manual draw created: draw_id={new_draw.id}, creator_id={new_draw.creator_id}")

        return ManualDrawResponse(
            success=True,
            message="Draw created successfully and is being processed.",
            draw_id=new_draw.id
        )

    except Exception as e:
        db.rollback()
        logger.error(f"Error while creating draw {str(e)}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error while creating draw: {str(e)}"
        )


@router.post("/draws/dynamic", response_model=DynamicDrawResponse, status_code=status.HTTP_201_CREATED)
async def create_dynamic_draw(
    draw_data: DynamicDrawCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    source: str = Depends(get_client_source)
):
    """
    Create a dynamic draw with a shareable invite code.
    
    - **Authentication Required:** Only authenticated users can create dynamic draws
    - The organizer is the first (and only) participant in the initial list
    - A unique invite_code is generated for others to join
    - Draw can be scheduled for a specific time (exact hour only) or executed manually later
    
    Parameters:
    - draw_data: DynamicDrawCreate - Draw settings and organizer information
    - db: Session - Database session dependency
    - current_user: User - Currently authenticated user (required)
    
    Returns:
    - DynamicDrawResponse: Contains draw ID and invite code
    
    Raises:
    - HTTPException: If there's an error during draw creation
    """
    try:
        invite_code = generate_invite_code(db, language=draw_data.language)
        
        new_draw = Draw(
            creator_id=current_user.id,
            draw_type=DrawType.DYNAMIC.value,
            status=DrawStatus.ACTIVE.value,
            require_address=draw_data.address_required,
            require_phone=draw_data.phone_number_required,
            draw_date=draw_data.draw_date,
            invite_code=invite_code,
            language=draw_data.language,
            source=source
        )
        db.add(new_draw)
        db.flush()
        
        organizer = draw_data.participants[0]
        organizer_participant = Participant(
            draw_id=new_draw.id,
            first_name=organizer.first_name,
            last_name=organizer.last_name,
            email=organizer.email,
            address=organizer.address,
            phone=organizer.phone,
            source=source
        )
        db.add(organizer_participant)
        db.commit()
        db.refresh(organizer_participant)

        from app.tasks.push_tasks import enqueue
        from app.tasks.email_tasks import send_draw_created_email_task
        enqueue(send_draw_created_email_task, new_draw.id)
        
        logger.info(
            f"Dynamic draw created: draw_id={new_draw.id}, "
            f"creator_id={current_user.id}, invite_code={invite_code}"
        )
        
        return DynamicDrawResponse(
            success=True,
            message="Draw created successfully. Share the invite code with participants.",
            draw_id=new_draw.id,
            invite_code=invite_code,
            participant_token=create_participant_token(organizer_participant.id, new_draw.id)
        )
        
    except Exception as e:
        db.rollback()
        logger.error(f"Error while creating dynamic draw: {str(e)}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error while creating draw: {str(e)}"
        )


@router.get("/draws/join/{invite_code}", response_model=DrawPublicInfo)
async def get_draw_public_info(
    invite_code: str,
    db: Session = Depends(get_db)
):
    """
    Get public information about a draw using its invite code.
    
    - **No Authentication Required:** This is a public endpoint
    - Returns basic draw information for participants to view before joining
    - Does not expose sensitive information (creator details, participant details)
    
    Parameters:
    - invite_code: str - The unique invite code of the draw
    - db: Session - Database session dependency
    
    Returns:
    - DrawPublicInfo: Public draw information
    
    Raises:
    - HTTPException 404: If draw not found
    """
    draw = db.query(Draw).filter(Draw.invite_code == invite_code).first()
    
    if not draw:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Draw not found"
        )
    
    participant_count = db.query(Participant).filter(
        Participant.draw_id == draw.id
    ).count()

    # The organizer is the first participant of a dynamic draw.
    organizer = (
        db.query(Participant)
        .filter(Participant.draw_id == draw.id)
        .order_by(Participant.created_at, Participant.id)
        .first()
    )
    
    return DrawPublicInfo(
        id=draw.id,
        require_address=draw.require_address,
        require_phone=draw.require_phone,
        draw_date=draw.draw_date,
        status=draw.status,
        participant_count=participant_count,
        language=draw.language,
        organizer_name=public_display_name(organizer.first_name, organizer.last_name) if organizer else None
    )


@router.post("/draws/join/{invite_code}", status_code=status.HTTP_201_CREATED)
async def join_draw(
    invite_code: str,
    participant_data: ParticipantJoinRequest,
    db: Session = Depends(get_db),
    source: str = Depends(get_client_source)
):
    """
    Join a draw using its invite code.
    
    - **No Authentication Required:** Anyone with the invite code can join
    - Email uniqueness is enforced (cannot join twice with same email)
    - Required fields are validated based on draw settings
    - Participant is immediately added to the draw
    
    Parameters:
    - invite_code: str - The unique invite code of the draw
    - participant_data: ParticipantJoinRequest - Participant information
    - db: Session - Database session dependency
    
    Returns:
    - Success message with participant info
    
    Raises:
    - HTTPException 404: If draw not found
    - HTTPException 400: If draw is not active
    - HTTPException 409: If email already registered in this draw
    - HTTPException 400: If required fields are missing
    """
    draw = db.query(Draw).filter(Draw.invite_code == invite_code).first()
    
    if not draw:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Draw not found"
        )
    
    # Check if draw is active
    if draw.status != DrawStatus.ACTIVE.value:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Draw is not active. Current status: {draw.status}"
        )
    
    participant_count = db.query(Participant).filter(Participant.draw_id == draw.id).count()
    if participant_count >= MAX_DRAW_PARTICIPANTS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This draw is full"
        )

    # Check email uniqueness in this draw
    existing_participant = db.query(Participant).filter(
        Participant.draw_id == draw.id,
        Participant.email == participant_data.email
    ).first()
    
    if existing_participant:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This email is already registered for this draw"
        )
    
    # Validate required fields
    if draw.require_address:
        if not participant_data.address or not participant_data.address.strip():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Address is required for this draw"
            )
    
    if draw.require_phone:
        if not participant_data.phone or not participant_data.phone.strip():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Phone number is required for this draw"
            )
    
    try:
        new_participant = Participant(
            draw_id=draw.id,
            first_name=participant_data.first_name,
            last_name=participant_data.last_name,
            email=participant_data.email,
            address=participant_data.address,
            phone=participant_data.phone,
            source=source
        )
        db.add(new_participant)
        db.commit()
        db.refresh(new_participant)
        
        from app.tasks.push_tasks import enqueue, send_participant_joined_push_task
        enqueue(
            send_participant_joined_push_task,
            draw.id,
            public_display_name(new_participant.first_name, new_participant.last_name)
        )
        from app.tasks.email_tasks import send_join_confirmation_email_task
        enqueue(send_join_confirmation_email_task, new_participant.id)

        logger.info(
            f"Participant joined draw: draw_id={draw.id}, "
            f"participant_id={new_participant.id}, email={participant_data.email}"
        )
        
        return {
            "success": True,
            "message": "Successfully joined the draw",
            "participantId": new_participant.id,
            "drawId": draw.id,
            "participantToken": create_participant_token(new_participant.id, draw.id)
        }
        
    except Exception as e:
        db.rollback()
        logger.error(f"Error while joining draw: {str(e)}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error while joining draw: {str(e)}"
        )


# Organizer Draw Management Endpoints

@router.get("/draws", response_model=List[DrawListItem])
async def get_draws_list(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Get list of draws created by the authenticated user.
    
    - **Authentication Required:** Only authenticated users can access
    - Returns all draws created by the current user
    - Draws are sorted by creation date (newest first)
    - Includes participant count for each draw
    
    Parameters:
    - db: Session - Database session dependency
    - current_user: User - Currently authenticated user
    
    Returns:
    - List[DrawListItem]: List of draws created by the user
    """
    draws = (
        db.query(Draw)
        .filter(Draw.creator_id == current_user.id)
        .order_by(Draw.created_at.desc())
        .all()
    )
    
    draw_items = []
    for draw in draws:
        participant_count = db.query(Participant).filter(
            Participant.draw_id == draw.id
        ).count()
        
        draw_items.append(
            DrawListItem(
                id=draw.id,
                draw_type=draw.draw_type,
                status=draw.status,
                invite_code=draw.invite_code,
                participant_count=participant_count,
                created_at=draw.created_at,
                draw_date=draw.draw_date,
                language=draw.language
            )
        )
    
    logger.info(f"Draw list retrieved: user_id={current_user.id}, count={len(draw_items)}")
    
    return draw_items


@router.get("/draws/{invite_code}", response_model=DrawDetailResponse)
async def get_draw_detail(
    invite_code: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Get draw details with participants list (organizer only).
    
    - **Authentication Required:** Only the organizer can access
    - Returns full draw information including all participants
    - Organizer can see all participant details
    
    Parameters:
    - invite_code: str - The draw invite code
    - db: Session - Database session dependency
    - current_user: User - Currently authenticated user
    
    Returns:
    - DrawDetailResponse: Full draw details with participants
    
    Raises:
    - HTTPException 404: If draw not found
    - HTTPException 403: If user is not the organizer
    """
    draw = db.query(Draw).filter(Draw.invite_code == invite_code).first()
    
    if not draw:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Draw not found"
        )
    
    if draw.creator_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You are not authorized to access this draw"
        )
    
    participants = db.query(Participant).filter(
        Participant.draw_id == draw.id
    ).all()
    
    participant_details = [
        ParticipantDetail(
            id=p.id,
            first_name=p.first_name,
            last_name=p.last_name,
            email=p.email,
            address=p.address,
            phone=p.phone,
            created_at=p.created_at
        )
        for p in participants
    ]
    
    exclusions = _exclusion_rows(db, draw.id)
    return DrawDetailResponse(
        exclusions=[_exclusion_item(row) for row in exclusions],
        exclusions_feasible=_exclusions_feasible(db, draw.id, exclusions),
        id=draw.id,
        draw_type=draw.draw_type,
        status=draw.status,
        invite_code=draw.invite_code,
        require_address=draw.require_address,
        require_phone=draw.require_phone,
        draw_date=draw.draw_date,
        created_at=draw.created_at,
        language=draw.language,
        participants=participant_details
    )


@router.delete("/draws/{draw_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_draw(
    draw_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Permanently delete a draw (organizer only).

    Removes the draw together with its participants, match results and the
    participants' device links. A draw that has already been held (completed,
    or has match results) cannot be deleted.

    Raises:
    - HTTPException 404: If draw not found
    - HTTPException 403: If user is not the organizer
    - HTTPException 400: If the draw has already been held
    """
    draw = db.query(Draw).filter(Draw.id == draw_id).first()

    if not draw:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Draw not found"
        )

    if draw.creator_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You are not authorized to delete this draw"
        )

    already_held = draw.status == DrawStatus.COMPLETED.value or (
        db.query(DrawResult.id).filter(DrawResult.draw_id == draw_id).first() is not None
    )
    if already_held:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="A draw that has already been held cannot be deleted"
        )

    # Delete dependents explicitly so this also works where FK cascades are off (e.g. SQLite).
    participant_ids = [pid for (pid,) in db.query(Participant.id).filter(Participant.draw_id == draw_id).all()]
    db.query(DrawResult).filter(DrawResult.draw_id == draw_id).delete(synchronize_session=False)
    if participant_ids:
        db.query(DeviceParticipant).filter(
            DeviceParticipant.participant_id.in_(participant_ids)
        ).delete(synchronize_session=False)
    db.delete(draw)
    db.commit()

    logger.info(f"Draw deleted: draw_id={draw_id}, participants={len(participant_ids)}, by_user={current_user.id}")


@router.delete("/draws/{draw_id}/participants/{participant_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_participant(
    draw_id: int,
    participant_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Delete a participant from a draw (organizer only).
    
    - **Authentication Required:** Only the organizer can delete
    - Cannot delete if draw is completed
    - Cannot delete the organizer themselves
    
    Parameters:
    - draw_id: int - The draw ID
    - participant_id: int - The participant ID to delete
    - db: Session - Database session dependency
    - current_user: User - Currently authenticated user
    
    Raises:
    - HTTPException 404: If draw or participant not found
    - HTTPException 403: If user is not the organizer
    - HTTPException 400: If draw is completed or trying to delete organizer
    """
    draw = db.query(Draw).filter(Draw.id == draw_id).first()
    
    if not draw:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Draw not found"
        )
    
    if draw.creator_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You are not authorized to modify this draw"
        )
    
    if draw.status == DrawStatus.COMPLETED.value:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot delete participants from a completed draw"
        )
    
    participant = db.query(Participant).filter(
        Participant.id == participant_id,
        Participant.draw_id == draw_id
    ).first()
    
    if not participant:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Participant not found in this draw"
        )
    
    # Check if this is the organizer (first participant)
    first_participant = db.query(Participant).filter(
        Participant.draw_id == draw_id
    ).order_by(Participant.created_at).first()
    
    if participant.id == first_participant.id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot delete the organizer from the draw"
        )
    
    db.query(DrawExclusion).filter(
        DrawExclusion.draw_id == draw_id,
        (DrawExclusion.participant_a_id == participant_id) | (DrawExclusion.participant_b_id == participant_id)
    ).delete(synchronize_session=False)
    db.delete(participant)
    db.commit()
    
    logger.info(
        f"Participant deleted: participant_id={participant_id}, "
        f"draw_id={draw_id}, by_user={current_user.id}"
    )


@router.put("/draws/{draw_id}/schedule")
async def update_draw_schedule(
    draw_id: int,
    schedule_data: UpdateDrawSchedule,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Update draw schedule date (organizer only).
    
    - **Authentication Required:** Only the organizer can update
    - Cannot update if draw is completed
    - Date must be in the future and at exact hour
    
    Parameters:
    - draw_id: int - The draw ID
    - schedule_data: UpdateDrawSchedule - New schedule data
    - db: Session - Database session dependency
    - current_user: User - Currently authenticated user
    
    Returns:
    - Success message with updated date
    
    Raises:
    - HTTPException 404: If draw not found
    - HTTPException 403: If user is not the organizer
    - HTTPException 400: If draw is completed
    """
    draw = db.query(Draw).filter(Draw.id == draw_id).first()
    
    if not draw:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Draw not found"
        )
    
    if draw.creator_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You are not authorized to modify this draw"
        )
    
    if draw.status == DrawStatus.COMPLETED.value:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot update schedule of a completed draw"
        )
    
    try:
        draw.draw_date = normalize_and_validate_draw_date(
            schedule_data.draw_date,
            draw.language
        )
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e)
        )

    # a new date reopens a draw that was closed for too few people,
    # and re-arms the day-before reminders and the "could not run" notice
    if draw.status == DrawStatus.NOT_COMPLETED.value:
        draw.status = DrawStatus.ACTIVE.value
    draw.reminder_sent_at = None
    draw.reminder_email_sent_at = None
    draw.not_run_notified_at = None
    
    db.commit()
    
    logger.info(
        f"Draw schedule updated: draw_id={draw_id}, "
        f"new_date={schedule_data.draw_date}, by_user={current_user.id}"
    )
    
    return {
        "success": True,
        "message": "Draw schedule updated successfully",
        "drawDate": draw.draw_date
    }


@router.post("/draws/{draw_id}/execute")
async def execute_draw(
    draw_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Manually trigger draw execution (organizer only).
    
    - **Authentication Required:** Only the organizer can execute
    - Cannot execute if draw is already completed
    - Minimum 3 participants required
    - Triggers the draw process asynchronously
    
    Parameters:
    - draw_id: int - The draw ID
    - db: Session - Database session dependency
    - current_user: User - Currently authenticated user
    
    Returns:
    - Success message
    
    Raises:
    - HTTPException 404: If draw not found
    - HTTPException 403: If user is not the organizer
    - HTTPException 400: If draw is completed or insufficient participants
    """
    draw = db.query(Draw).filter(Draw.id == draw_id).first()
    
    if not draw:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Draw not found"
        )
    
    if draw.creator_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You are not authorized to execute this draw"
        )
    
    if draw.status == DrawStatus.COMPLETED.value:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Draw is already completed"
        )
    
    participant_count = db.query(Participant).filter(
        Participant.draw_id == draw_id
    ).count()
    
    if participant_count < 3:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Minimum 3 participants required. Current: {participant_count}"
        )

    if not _exclusions_feasible(db, draw_id):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="exclusions_impossible"
        )
    
    draw.status = DrawStatus.IN_PROGRESS.value
    db.commit()
    
    from app.tasks.draw import process_draw
    process_draw.delay(draw_id)
    
    logger.info(
        f"Draw execution triggered: draw_id={draw_id}, by_user={current_user.id}"
    )
    
    return {
        "success": True,
        "message": "Draw execution started. Results will be sent via email."
    }


@router.get("/draws/{invite_code}/my-result", response_model=MatchResult)
async def get_my_result_as_organizer(
    invite_code: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Return the authenticated organizer's own match in a draw they created.

    The organizer takes part in dynamic draws with their own email; their
    participant record is found by matching the account email.
    """
    draw = db.query(Draw).filter(Draw.invite_code == invite_code).first()
    if not draw:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Draw not found")
    if draw.creator_id != current_user.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="You are not authorized to access this draw")

    participant = db.query(Participant).filter(
        Participant.draw_id == draw.id,
        Participant.email == current_user.email
    ).first()
    if not participant:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="You are not a participant of this draw")

    return build_match_result(db, draw, participant)


# ---------------------------------------------------------------------------
# "Must not draw each other" pairs (organizer only)
# ---------------------------------------------------------------------------

def _exclusion_rows(db: Session, draw_id: int) -> List[DrawExclusion]:
    return db.query(DrawExclusion).filter(DrawExclusion.draw_id == draw_id).order_by(DrawExclusion.id).all()


def _exclusion_item(row: DrawExclusion) -> ExclusionItem:
    return ExclusionItem(id=row.id, participant_ids=[row.participant_a_id, row.participant_b_id])


def _exclusions_feasible(db: Session, draw_id: int, rows: Optional[List[DrawExclusion]] = None) -> bool:
    """True when a valid draw exists for the current participants and pairs (or there are no pairs)."""
    rows = _exclusion_rows(db, draw_id) if rows is None else rows
    if not rows:
        return True
    ids = [pid for (pid,) in db.query(Participant.id).filter(Participant.draw_id == draw_id).all()]
    return matching.is_feasible(ids, [(r.participant_a_id, r.participant_b_id) for r in rows])


def _add_exclusions(db: Session, draw_id: int, pairs) -> None:
    for pair in matching.normalize_pairs(pairs):
        a, b = sorted(pair)
        db.add(DrawExclusion(draw_id=draw_id, participant_a_id=a, participant_b_id=b))


def _editable_draw(db: Session, draw_id: int, user: User) -> Draw:
    draw = db.query(Draw).filter(Draw.id == draw_id).first()
    if not draw:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Draw not found")
    if draw.creator_id != user.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="You are not authorized to modify this draw")
    if draw.status in (DrawStatus.COMPLETED.value, DrawStatus.IN_PROGRESS.value):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="The draw has already run")
    return draw


@router.post("/draws/{draw_id}/exclusions", response_model=ExclusionResponse, status_code=status.HTTP_201_CREATED)
async def add_exclusion(
    draw_id: int,
    payload: ExclusionCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Make two participants never draw each other (e.g. a couple). Organizer only.

    The pair is accepted even if no draw is possible yet (more people may still join);
    `exclusionsFeasible` tells whether the draw could run right now.
    """
    draw = _editable_draw(db, draw_id, current_user)
    a, b = payload.participant_ids
    found = db.query(Participant.id).filter(Participant.draw_id == draw.id, Participant.id.in_([a, b])).count()
    if found != 2:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Participant not found in this draw")
    row = db.query(DrawExclusion).filter(
        DrawExclusion.draw_id == draw.id, DrawExclusion.participant_a_id == a, DrawExclusion.participant_b_id == b
    ).first()
    if not row:
        row = DrawExclusion(draw_id=draw.id, participant_a_id=a, participant_b_id=b)
        db.add(row)
        db.commit()
        db.refresh(row)
        logger.info(f"Exclusion added: draw_id={draw.id}, pair=({a}, {b}), by_user={current_user.id}")
    return ExclusionResponse(exclusion=_exclusion_item(row), exclusions_feasible=_exclusions_feasible(db, draw.id))


@router.delete("/draws/{draw_id}/exclusions/{exclusion_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_exclusion(
    draw_id: int,
    exclusion_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Remove a "must not draw each other" pair. Organizer only."""
    draw = _editable_draw(db, draw_id, current_user)
    row = db.query(DrawExclusion).filter(DrawExclusion.id == exclusion_id, DrawExclusion.draw_id == draw.id).first()
    if not row:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Exclusion not found")
    db.delete(row)
    db.commit()
