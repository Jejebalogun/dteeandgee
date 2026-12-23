from flask import Blueprint, jsonify
from src.models.user import User
from src.utils.security import admin_required

user_bp = Blueprint('user', __name__)


@user_bp.route('/users', methods=['GET'])
@admin_required
def get_users():
    users = User.query.order_by(User.created_at.desc()).all()
    return jsonify({'users': [user.to_dict() for user in users]})


@user_bp.route('/users/<int:user_id>', methods=['GET'])
@admin_required
def get_user(user_id):
    user = User.query.get_or_404(user_id)
    return jsonify(user.to_dict())
