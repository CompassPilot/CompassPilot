#pragma once
#include "rednose/helpers/ekf.h"
extern "C" {
void car_update_25(double *in_x, double *in_P, double *in_z, double *in_R, double *in_ea);
void car_update_24(double *in_x, double *in_P, double *in_z, double *in_R, double *in_ea);
void car_update_30(double *in_x, double *in_P, double *in_z, double *in_R, double *in_ea);
void car_update_26(double *in_x, double *in_P, double *in_z, double *in_R, double *in_ea);
void car_update_27(double *in_x, double *in_P, double *in_z, double *in_R, double *in_ea);
void car_update_29(double *in_x, double *in_P, double *in_z, double *in_R, double *in_ea);
void car_update_28(double *in_x, double *in_P, double *in_z, double *in_R, double *in_ea);
void car_update_31(double *in_x, double *in_P, double *in_z, double *in_R, double *in_ea);
void car_err_fun(double *nom_x, double *delta_x, double *out_8201292185101526311);
void car_inv_err_fun(double *nom_x, double *true_x, double *out_1905429883050947519);
void car_H_mod_fun(double *state, double *out_1328488639911370205);
void car_f_fun(double *state, double dt, double *out_1337504084969012282);
void car_F_fun(double *state, double dt, double *out_7989818514755867053);
void car_h_25(double *state, double *unused, double *out_4719308262831683975);
void car_H_25(double *state, double *unused, double *out_7925067207885944174);
void car_h_24(double *state, double *unused, double *out_4845689861133370824);
void car_H_24(double *state, double *unused, double *out_8295969081844738880);
void car_h_30(double *state, double *unused, double *out_2472240850023827821);
void car_H_30(double *state, double *unused, double *out_3604986524331990687);
void car_h_26(double *state, double *unused, double *out_2529432417637017824);
void car_H_26(double *state, double *unused, double *out_4183563889011887950);
void car_h_27(double *state, double *unused, double *out_7328394293464018495);
void car_H_27(double *state, double *unused, double *out_5779749836132415598);
void car_h_29(double *state, double *unused, double *out_1168266387799721497);
void car_H_29(double *state, double *unused, double *out_3094755180017598503);
void car_h_28(double *state, double *unused, double *out_6384884440562356060);
void car_H_28(double *state, double *unused, double *out_8177154197087129077);
void car_h_31(double *state, double *unused, double *out_8356757791085706325);
void car_H_31(double *state, double *unused, double *out_7955713169762904602);
void car_predict(double *in_x, double *in_P, double *in_Q, double dt);
void car_set_mass(double x);
void car_set_rotational_inertia(double x);
void car_set_center_to_front(double x);
void car_set_center_to_rear(double x);
void car_set_stiffness_front(double x);
void car_set_stiffness_rear(double x);
}