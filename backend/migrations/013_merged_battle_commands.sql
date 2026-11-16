-- 合并五点共同规划、单位交互与手动战斗命令，不改写旧迁移和对局。
ALTER TABLE sandbox.game_commands DROP CONSTRAINT game_commands_command_type_check;
ALTER TABLE sandbox.game_commands ADD CONSTRAINT game_commands_command_type_check CHECK (
    command_type IN ('set_preparation', 'set_ready', 'set_tasks', 'start_game', 'pause', 'continue',
        'advance_step', 'review_proposal', 'trigger_condition', 'create_save', 'restore_save',
        'begin_exit', 'complete_exit', 'configure_army', 'deploy_army', 'move_unit', 'reload_demo_plan',
        'place_barracks', 'delete_unit', 'movement_order', 'advance_deployment_movement', 'spawn_from_barracks',
        'enable_coordination', 'review_agent_plan', 'settle_goal_stage', 'surrender', 'archive_match',
        'enable_unit_interactions', 'unit_order', 'battle_draft', 'battle_submit', 'battle_resolve',
        'enable_fivepoint', 'submit_fivepoint_plan', 'retry_fivepoint_planning', 'abort_fivepoint',
        'fivepoint_planning')
);
