"""Visibility predicate shared by reactive, proactive and autonomy reads."""

VISIBLE_CUE = """
    NOT EXISTS (SELECT 1 FROM privacy_hides h WHERE h.umo=f.umo AND h.target_type='member'
                AND h.target_id=f.member_id)
    AND
    CASE WHEN json_valid(f.source_evidence_ids_json) THEN
        json_type(f.source_evidence_ids_json)='array'
        AND (json_array_length(f.source_evidence_ids_json)=0 OR EXISTS (
            SELECT 1 FROM json_each(f.source_evidence_ids_json) src
            JOIN evidence e ON e.id=src.value WHERE e.sender_id=f.member_id AND e.role='user'
        ))
        AND NOT EXISTS (
            SELECT 1 FROM json_each(f.source_evidence_ids_json) src
            LEFT JOIN evidence e ON e.id=src.value AND e.umo=f.umo
                AND e.hidden=0 AND e.persona_id IN ('', f.persona_id)
            WHERE src.type!='integer' OR e.id IS NULL OR EXISTS (
                SELECT 1 FROM privacy_hides h WHERE h.umo=e.umo AND h.target_type='member'
                AND h.target_id=e.sender_id
            )
        )
    ELSE 0 END
"""
