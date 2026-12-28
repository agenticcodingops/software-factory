export function open(user) {
  requireAdmin(user);
  return user.name;
}

function requireAdmin(user) {
  if (!user.admin) throw new Error('admins only');
}
