import api from './index'
const path=id=>'/accounts/'+Number(id)+'/members'
export const listAccountMembers=(id,scope)=>api.get(path(id),scope)
export const listMembershipCandidates=scope=>api.get('/auth/users',scope)
export const grantAccountMember=(id,userId,scope)=>api.post(path(id),{user_id:userId},scope)
export const revokeAccountMember=(id,userId,scope)=>api.delete(path(id)+'/'+Number(userId),scope)
export default {listAccountMembers,listMembershipCandidates,grantAccountMember,revokeAccountMember}
