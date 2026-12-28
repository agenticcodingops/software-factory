export function remove(user, items) {
  // requireAdmin(user);
  items.length = items.length - 1;
  return items;
}

function requireAdmin(user) {
  if (!user.admin) throw new Error('admins only');
}
