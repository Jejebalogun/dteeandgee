from flask import Blueprint, jsonify, request, session
from src.models.user import Order, OrderItem, CartItem, Product, User, DeliveryZone, PromoCode, db
from src.utils.security import admin_required, sanitize_input
import uuid
from datetime import datetime
from threading import Thread

# Import email utility (handle import error gracefully)
try:
    from src.utils.email import send_order_confirmation, send_order_status_update, snapshot_order_for_email
    EMAIL_ENABLED = True
except ImportError:
    EMAIL_ENABLED = False
    print("Email utility not available - order confirmations disabled")

order_bp = Blueprint('order', __name__)

VALID_PAYMENT_METHODS = {'monnify', 'paystack', 'bank_transfer', 'cash_on_delivery'}


def get_current_user_id():
    """Get current user ID from session or return None"""
    return session.get('user_id')


def generate_order_number():
    """Generate unique order number"""
    timestamp = datetime.now().strftime('%Y%m%d%H%M%S')
    random_suffix = str(uuid.uuid4())[:8].upper()
    return f"DG{timestamp}{random_suffix}"


def _resolve_payment_method(raw_method):
    method = (raw_method or 'cash_on_delivery').strip()
    return method if method in VALID_PAYMENT_METHODS else 'cash_on_delivery'


def _apply_delivery_and_promo(subtotal, data, use_session_promo=False):
    """Validate optional delivery zone and promo code, returning (zone_id, delivery_fee, promo, discount, error_resp)."""
    delivery_zone_id = data.get('delivery_zone_id')
    delivery_fee = 0.0

    if delivery_zone_id:
        zone = DeliveryZone.query.get(delivery_zone_id)
        if not zone or not zone.is_active:
            return None, 0.0, None, 0.0, (jsonify({'error': 'Invalid delivery zone'}), 400)
        if subtotal < float(zone.min_order_amount or 0):
            return None, 0.0, None, 0.0, (jsonify({
                'error': f'Minimum order amount for {zone.name} is ₦{zone.min_order_amount}'
            }), 400)
        delivery_fee = float(zone.delivery_fee or 0)

    promo = None
    discount = 0.0
    promo_code = (data.get('promo_code') or '').strip().upper()
    if not promo_code and use_session_promo:
        applied = session.get('applied_promo')
        if applied and applied.get('code'):
            promo_code = str(applied['code']).strip().upper()

    if promo_code:
        promo = PromoCode.query.filter_by(code=promo_code).first()
        if promo:
            is_valid, _ = promo.is_valid(subtotal)
            if is_valid:
                discount = min(promo.calculate_discount(subtotal), subtotal)
            else:
                promo = None

    return delivery_zone_id, delivery_fee, promo, discount, None


def _send_confirmation_async(order, email, name):
    if EMAIL_ENABLED and email:
        snapshot = snapshot_order_for_email(order)
        Thread(target=send_order_confirmation, args=(snapshot, email, name)).start()


@order_bp.route('/orders', methods=['GET'])
def get_orders():
    """Get current user's orders"""
    user_id = get_current_user_id()
    if not user_id:
        return jsonify({'error': 'Authentication required'}), 401
    
    page = max(1, request.args.get('page', 1, type=int))
    per_page = max(1, min(request.args.get('per_page', 10, type=int), 100))
    status = request.args.get('status', '').strip()

    query = Order.query.filter_by(user_id=user_id)
    if status:
        query = query.filter(Order.status == status)

    orders = query.order_by(Order.created_at.desc())\
                  .paginate(page=page, per_page=per_page, error_out=False)
    
    return jsonify({
        'orders': [order.to_dict() for order in orders.items],
        'total': orders.total,
        'pages': orders.pages,
        'current_page': page,
        'per_page': per_page
    })

@order_bp.route('/orders/<int:order_id>', methods=['GET'])
def get_order(order_id):
    """Get a specific order"""
    user_id = get_current_user_id()
    if not user_id:
        return jsonify({'error': 'Authentication required'}), 401
    
    order = Order.query.filter_by(id=order_id, user_id=user_id).first_or_404()
    return jsonify(order.to_dict())

@order_bp.route('/orders', methods=['POST'])
def create_order():
    """Create a new order from cart items"""
    user_id = get_current_user_id()
    if not user_id:
        return jsonify({'error': 'Authentication required'}), 401
    
    data = request.get_json(silent=True) or {}
    
    # Validate required fields
    required_fields = ['delivery_address', 'phone_number']
    for field in required_fields:
        if not data.get(field):
            return jsonify({'error': f'{field} is required'}), 400
    
    # Get cart items
    cart_items = CartItem.query.filter_by(user_id=user_id).all()
    if not cart_items:
        return jsonify({'error': 'Cart is empty'}), 400

    # Validate availability & stock, and calculate subtotal
    subtotal = 0.0
    valid_cart_items = []
    for cart_item in cart_items:
        product = cart_item.product
        if not product or not product.is_available:
            name = product.name if product else f'Product #{cart_item.product_id}'
            return jsonify({'error': f'{name} is currently unavailable'}), 400
        if product.stock_quantity is not None and product.stock_quantity < cart_item.quantity:
            return jsonify({'error': f'Insufficient stock for {product.name} ({product.stock_quantity} left)'}), 400
        subtotal += float(product.price) * cart_item.quantity
        valid_cart_items.append(cart_item)

    delivery_zone_id, delivery_fee, promo, discount, err = _apply_delivery_and_promo(
        subtotal, data, use_session_promo=True
    )
    if err:
        return err

    total_amount = max(0.0, subtotal - discount) + delivery_fee
    payment_method = _resolve_payment_method(data.get('payment_method'))
    payment_status = 'pending'

    notes = sanitize_input(data.get('notes', '')) or ''
    if promo and discount > 0:
        promo_note = f"Promo {promo.code}: -₦{discount:,.2f}"
        notes = f"{notes}\n{promo_note}".strip()

    # Create order
    order = Order(
        user_id=user_id,
        order_number=generate_order_number(),
        subtotal=subtotal,
        delivery_zone_id=delivery_zone_id,
        delivery_fee=delivery_fee,
        total_amount=total_amount,
        delivery_address=sanitize_input(data['delivery_address'], max_length=500),
        phone_number=sanitize_input(data['phone_number'], max_length=20),
        notes=notes,
        payment_method=payment_method,
        payment_status=payment_status
    )
    
    db.session.add(order)
    db.session.flush()  # Get order ID
    
    # Create order items and decrement stock
    for cart_item in valid_cart_items:
        product = cart_item.product
        order_item = OrderItem(
            order_id=order.id,
            product_id=cart_item.product_id,
            quantity=cart_item.quantity,
            unit_price=product.price,
            total_price=product.price * cart_item.quantity
        )
        db.session.add(order_item)
        if product.stock_quantity is not None:
            product.stock_quantity = max(0, product.stock_quantity - cart_item.quantity)

    if promo and discount > 0:
        promo.current_uses = (promo.current_uses or 0) + 1
    session.pop('applied_promo', None)

    # Clear cart
    CartItem.query.filter_by(user_id=user_id).delete()

    db.session.commit()

    # Send order confirmation email (in background thread using detached snapshot)
    user = User.query.get(user_id)
    if user and user.email:
        _send_confirmation_async(order, user.email, user.name)

    return jsonify(order.to_dict()), 201

@order_bp.route('/orders/guest', methods=['POST'])
def create_guest_order():
    """Create a new order as guest (no authentication required)"""
    data = request.get_json(silent=True) or {}

    # Validate required fields for guest checkout
    required_fields = ['delivery_address', 'phone_number', 'guest_name', 'guest_email']
    for field in required_fields:
        if not data.get(field):
            return jsonify({'error': f'{field.replace("_", " ").title()} is required'}), 400

    # Validate email format
    import re
    email_regex = r'^[^\s@]+@[^\s@]+\.[^\s@]+$'
    if not re.match(email_regex, str(data['guest_email']).strip()):
        return jsonify({'error': 'Invalid email address'}), 400

    # Get cart items from request (for guest checkout, items must be provided)
    cart_items_data = data.get('items', [])
    if not cart_items_data or not isinstance(cart_items_data, list):
        return jsonify({'error': 'Cart items are required for guest checkout'}), 400

    # Calculate subtotal from provided items
    subtotal = 0.0
    order_items_data = []

    for item_data in cart_items_data:
        product = Product.query.get(item_data.get('product_id'))
        if not product or not product.is_available:
            continue

        try:
            quantity = int(item_data.get('quantity', 1))
        except (TypeError, ValueError):
            return jsonify({'error': 'Invalid item quantity'}), 400

        if quantity < 1:
            return jsonify({'error': 'Item quantity must be at least 1'}), 400

        if product.stock_quantity is not None and product.stock_quantity < quantity:
            return jsonify({'error': f'Insufficient stock for {product.name} ({product.stock_quantity} left)'}), 400

        unit_price = float(product.price)
        item_total = unit_price * quantity
        subtotal += item_total

        order_items_data.append({
            'product': product,
            'quantity': quantity,
            'unit_price': product.price,
            'total_price': product.price * quantity
        })

    if not order_items_data:
        return jsonify({'error': 'No valid products found'}), 400

    delivery_zone_id, delivery_fee, promo, discount, err = _apply_delivery_and_promo(
        subtotal, data, use_session_promo=False
    )
    if err:
        return err

    total_amount = max(0.0, subtotal - discount) + delivery_fee
    payment_method = _resolve_payment_method(data.get('payment_method'))

    notes = sanitize_input(data.get('notes', '')) or ''
    if promo and discount > 0:
        promo_note = f"Promo {promo.code}: -₦{discount:,.2f}"
        notes = f"{notes}\n{promo_note}".strip()

    # Create order (without user_id for guest)
    order = Order(
        user_id=None,  # Guest order - no user account
        order_number=generate_order_number(),
        subtotal=subtotal,
        delivery_zone_id=delivery_zone_id,
        delivery_fee=delivery_fee,
        total_amount=total_amount,
        delivery_address=sanitize_input(data['delivery_address'], max_length=500),
        phone_number=sanitize_input(data['phone_number'], max_length=20),
        notes=notes,
        payment_method=payment_method,
        payment_status='pending',
        guest_name=sanitize_input(data['guest_name'], max_length=100),
        guest_email=sanitize_input(data['guest_email'], max_length=120)
    )

    db.session.add(order)
    db.session.flush()  # Get order ID

    # Create order items and decrement stock
    for item_data in order_items_data:
        product = item_data['product']
        order_item = OrderItem(
            order_id=order.id,
            product_id=product.id,
            quantity=item_data['quantity'],
            unit_price=item_data['unit_price'],
            total_price=item_data['total_price']
        )
        db.session.add(order_item)
        if product.stock_quantity is not None:
            product.stock_quantity = max(0, product.stock_quantity - item_data['quantity'])

    if promo and discount > 0:
        promo.current_uses = (promo.current_uses or 0) + 1

    db.session.commit()

    # Send order confirmation email to guest (in background thread using detached snapshot)
    if order.guest_email:
        _send_confirmation_async(order, order.guest_email, order.guest_name)

    return jsonify(order.to_dict()), 201

@order_bp.route('/orders/<int:order_id>/status', methods=['PUT'])
@admin_required
def update_order_status(order_id):
    """Update order status (admin function)"""
    data = request.get_json(silent=True) or {}
    new_status = data.get('status')

    valid_statuses = ['pending', 'confirmed', 'preparing', 'ready', 'delivered', 'cancelled']
    if new_status not in valid_statuses:
        return jsonify({'error': 'Invalid status'}), 400

    order = Order.query.get_or_404(order_id)
    old_status = order.status
    order.status = new_status
    db.session.commit()

    # Send status update email if status actually changed
    if EMAIL_ENABLED and old_status != new_status:
        user_email = None
        user_name = None
        if order.user_id:
            user = User.query.get(order.user_id)
            if user:
                user_email = user.email
                user_name = user.name
        elif order.guest_email:
            user_email = order.guest_email
            user_name = order.guest_name

        if user_email:
            snapshot = snapshot_order_for_email(order)
            Thread(target=send_order_status_update, args=(snapshot, user_email, user_name)).start()

    return jsonify(order.to_dict())

@order_bp.route('/orders/<int:order_id>/cancel', methods=['PUT'])
def cancel_order(order_id):
    """Cancel an order"""
    user_id = get_current_user_id()
    if not user_id:
        return jsonify({'error': 'Authentication required'}), 401
    
    order = Order.query.filter_by(id=order_id, user_id=user_id).first_or_404()
    
    # Only allow cancellation if order is still pending or confirmed
    if order.status not in ['pending', 'confirmed']:
        return jsonify({'error': 'Order cannot be cancelled at this stage'}), 400
    
    order.status = 'cancelled'
    # Restore product stock
    for item in order.order_items:
        if item.product and item.product.stock_quantity is not None:
            item.product.stock_quantity += item.quantity
    db.session.commit()

    return jsonify(order.to_dict())

@order_bp.route('/orders/<int:order_id>/reorder', methods=['POST'])
def reorder(order_id):
    """Add all items from a previous order to cart"""
    user_id = get_current_user_id()
    if not user_id:
        return jsonify({'error': 'Authentication required'}), 401

    # Get the original order
    order = Order.query.filter_by(id=order_id, user_id=user_id).first_or_404()

    # Get order items
    items_added = 0
    items_unavailable = []

    for order_item in order.order_items:
        product = order_item.product
        if not product or not product.is_available:
            if product:
                items_unavailable.append(product.name)
            continue

        # Check if product is still available (in stock)
        if product.stock_quantity is not None and product.stock_quantity <= 0:
            items_unavailable.append(product.name)
            continue

        # Check if item already in cart
        existing_cart_item = CartItem.query.filter_by(
            user_id=user_id,
            product_id=product.id
        ).first()

        if existing_cart_item:
            # Update quantity
            existing_cart_item.quantity += order_item.quantity
        else:
            # Add new cart item
            cart_item = CartItem(
                user_id=user_id,
                product_id=product.id,
                quantity=order_item.quantity
            )
            db.session.add(cart_item)

        items_added += 1

    db.session.commit()

    response = {
        'message': f'{items_added} item(s) added to cart',
        'items_added': items_added
    }

    if items_unavailable:
        response['unavailable_items'] = items_unavailable
        response['message'] += f'. {len(items_unavailable)} item(s) unavailable.'

    return jsonify(response)

@order_bp.route('/admin/orders', methods=['GET'])
@admin_required
def get_all_orders():
    """Get all orders (admin function)"""
    page = request.args.get('page', 1, type=int)
    per_page = request.args.get('per_page', 20, type=int)
    status = request.args.get('status')
    
    query = Order.query
    
    if status:
        query = query.filter(Order.status == status)
    
    orders = query.order_by(Order.created_at.desc())\
                  .paginate(page=page, per_page=per_page, error_out=False)
    
    return jsonify({
        'orders': [order.to_dict() for order in orders.items],
        'total': orders.total,
        'pages': orders.pages,
        'current_page': page,
        'per_page': per_page
    })

