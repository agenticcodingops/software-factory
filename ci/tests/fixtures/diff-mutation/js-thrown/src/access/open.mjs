export function open(user) {
  requireAdmin(user);
  return user.secret;
}

function requireAdmin(user) {
  if (!user.admin) throw new Error('admins only');
}
